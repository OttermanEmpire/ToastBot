"""Run with: uv run python -m unittest -b"""

import asyncio
import json
import os
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

# Config is read at import time, so it must be set before importing the bot.
_dir = tempfile.TemporaryDirectory()
os.environ.update(
    DISCORD_TOKEN="x",
    OPENAI_API_KEY="x",
    MONITORED_GUILDS='{"1": [2]}',
    INACTIVE_ROLE_ID="5",
    REMOVE_ROLE_IDS_ON_INACTIVE="6",
    IGNORED_ROLE_IDS="8",
    MODERATOR_ROLE_ID="20",
    ADMIN_ROLE_ID="",
    BOOSTER_REQUIRED_ROLE_ID="21",
    BOOSTER_ROLE_ANCHOR_ID="22",
    VRC_ADULT_ROLE_ID="40",
    VOICE_TEXT_CHANNELS="[30]",
    INACTIVE_CHANNEL_ID="50",
    EXCLUDED_USER_IDS="77",
    VRC_USERNAME="u",
    VRC_PASSWORD="p",
    VRC_TOTP_SECRET="JBSWY3DPEHPK3PXP",
    VRC_GROUP_ID="grp_x",
    VRC_ADULT_CHECK_DELAY_SECONDS="0",
    ACTIVITY_DB_FILE=f"{_dir.name}/activity.json",
    BOOSTER_ROLES_FILE=f"{_dir.name}/booster_roles.json",
    VOICE_WARNED_USERS_FILE=f"{_dir.name}/warned.json",
    VRC_LINKS_DB_FILE=f"{_dir.name}/vrc_links.json",
)

import discord

import activity
import bot
import describe
import vrchat

NOW = datetime.now(timezone.utc)
OLD = (NOW - timedelta(days=200)).isoformat()
HISTORY = {"99": {"messages": {OLD[:10]: {"2": 1}}}}  # tracking began 200 days ago
USER_A = "usr_" + "a" * 36
USER_B = "usr_" + "b" * 36


def http_error(status, code=0, cls=discord.HTTPException):
    return cls(NS(status=status, reason="x"), {"code": code, "message": "x"})


def forbidden():
    return http_error(403, 50013, discord.Forbidden)


def not_found():
    return http_error(404, 10008, discord.NotFound)


class Role:
    """Enough of discord.Role: hashable, and ordered by position."""

    def __init__(self, id, name="role", position=1):
        self.id, self.name, self.position = id, name, position
        self.hoist = True
        self.color = discord.Color(0xFF0000)
        self.edit = AsyncMock()

    def __ge__(self, other):
        return self.position >= other.position

    def is_assignable(self):
        return True


def make_member(id=1, roles=(), **kwargs):
    """A member whose add_roles/remove_roles really change .roles."""
    member = Mock(spec=discord.Member, id=id, bot=False, roles=list(roles), premium_since=None)
    member.display_name = f"user{id}"
    member.guild_permissions = NS(administrator=False)
    member.add_roles = AsyncMock(side_effect=lambda *r, **_: member.roles.extend(r))
    member.remove_roles = AsyncMock(side_effect=lambda *r, **_: [member.roles.remove(x) for x in r])
    member.configure_mock(**kwargs)
    return member


def make_interaction(user, guild=None):
    return Mock(
        user=user, guild=guild, response=AsyncMock(), followup=AsyncMock(), original_response=AsyncMock()
    )


def reply_text(interaction):
    """Everything the bot answered, through either response or followup."""
    calls = interaction.response.send_message.await_args_list + interaction.followup.send.await_args_list
    return " ".join(str(call.args[0]) for call in calls if call.args)


def link_to(user_id, name="A"):
    return {"vrc_user_id": user_id, "vrc_display_name": name}


async def no_sleep(*_):
    pass


async def aiter_of(items):
    for item in items:
        yield item


class TestCase(unittest.IsolatedAsyncioTestCase):
    def patch(self, target, **attributes):
        for name, value in attributes.items():
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)


class Inactivity(TestCase):
    def setUp(self):
        self.inactive, self.perk = Role(5), Role(6)
        self.member = make_member(roles=[self.perk], joined_at=NOW - timedelta(days=400))
        self.guild = Mock(members=[self.member], get_role={5: self.inactive, 6: self.perk}.get)
        self.patch(activity, _client=NS(guilds=[self.guild]))

    async def tagged(self, record=None, history=HISTORY):
        activity.save_db({**history, **({"1": record} if record else {})})
        return bool(await activity.mark_inactive_members())

    async def imback(self):
        interaction = make_interaction(self.member, self.guild)
        await activity.imback_command.callback(interaction)
        return reply_text(interaction)

    async def test_quiet_member_is_tagged(self):
        self.assertTrue(await self.tagged({"last_seen": OLD}))

    async def test_recently_active_member_is_not_tagged(self):
        self.assertFalse(await self.tagged({"last_message": OLD, "last_voice": NOW.isoformat()}))

    async def test_rejoined_member_is_not_tagged(self):
        self.member.joined_at = NOW
        self.assertFalse(await self.tagged({"last_seen": OLD}))

    async def test_lost_db_tags_nobody(self):
        self.assertFalse(await self.tagged(history={}))

    async def test_exempt_members_are_not_tagged(self):
        for change in ({"bot": True}, {"id": 77}, {"roles": [Role(8)]}, {"roles": [self.inactive]}):
            with self.subTest(change):
                member = make_member(joined_at=NOW - timedelta(days=400), **change)
                self.guild.members = [member]
                self.assertFalse(await self.tagged())
                member.add_roles.assert_not_awaited()

    async def test_tagging_failure_strips_nothing(self):
        self.member.add_roles = AsyncMock(side_effect=forbidden())
        self.assertFalse(await self.tagged({"last_seen": OLD}))
        self.assertEqual(self.member.roles, [self.perk])

    async def test_imback_restores_roles_and_counts_as_activity(self):
        self.assertTrue(await self.tagged({"last_seen": OLD}))
        self.assertEqual(self.member.roles, [self.inactive])
        self.assertIn("Welcome back", await self.imback())
        self.assertEqual(self.member.roles, [self.perk])
        self.assertNotIn("stripped_role_ids", activity.load_db()["1"])
        self.assertEqual(await activity.mark_inactive_members(), [])

    async def test_failed_restore_can_be_retried(self):
        await self.tagged({"last_seen": OLD})
        with patch.object(self.member, "add_roles", AsyncMock(side_effect=http_error(503))):
            self.assertIn("run /imback again", await self.imback())
        self.assertIn(self.inactive, self.member.roles)
        await self.imback()
        self.assertEqual(self.member.roles, [self.perk])

    async def test_unrestorable_roles_do_not_lock_member_out(self):
        await self.tagged({"last_seen": OLD})
        self.member.add_roles = AsyncMock(side_effect=forbidden())
        self.assertIn("ask a moderator", await self.imback())
        self.assertEqual(self.member.roles, [])
        self.assertEqual(activity.load_db()["1"]["stripped_role_ids"], [6])

    async def test_imback_without_inactive_role_changes_nothing(self):
        activity.save_db({"1": {"stripped_role_ids": [6]}})
        self.member.roles = []
        self.assertIn("don't currently have", await self.imback())
        self.member.add_roles.assert_not_awaited()

    async def test_role_list_is_saved_before_removal(self):
        async def crash(*_, **__):
            self.assertEqual(activity.load_db()["1"]["stripped_role_ids"], [6])
            raise RuntimeError("restart")

        self.member.remove_roles = crash
        with self.assertRaisesRegex(RuntimeError, "restart"):
            await self.tagged({"last_seen": OLD})


class Tracking(TestCase):
    def setUp(self):
        activity.save_db({})
        self.patch(activity, _vc_join_times={}, _pending_bans=set(), _newest_recorded="")

    async def test_messages_and_reactions_are_counted(self):
        message = NS(author=make_member(), channel=NS(id=2), created_at=NOW)
        await activity.handle_message(message)
        await activity.handle_message(message)
        await activity.handle_raw_reaction_add(NS(member=make_member(), user_id=1, guild_id=1, channel_id=2))
        record = activity.load_db()["1"]
        self.assertEqual(activity.sum_stat(record, "messages"), 2)
        self.assertEqual(activity.sum_stat(record, "reactions"), 1)
        self.assertEqual(record["last_message"], NOW.isoformat())
        self.assertIn("last_reaction", record)

    async def test_bots_and_excluded_users_are_ignored(self):
        for author in (make_member(77), make_member(5, bot=True)):
            await activity.handle_message(NS(author=author, channel=NS(id=2), created_at=NOW))
            await activity.handle_raw_reaction_add(
                NS(member=author, user_id=author.id, guild_id=1, channel_id=2)
            )
        self.assertEqual(activity.load_db(), {})

    async def test_voice_time(self):
        member, nowhere = make_member(), NS(channel=None)
        room, other = NS(channel=NS(id=30)), NS(channel=NS(id=31))
        await activity.handle_voice_state_update(member, nowhere, room)
        self.assertEqual(activity._vc_join_times[1][0], 30)
        activity._vc_join_times[1] = (30, datetime.now(timezone.utc) - timedelta(seconds=90))
        await activity.handle_voice_state_update(member, room, other)
        self.assertEqual(activity._vc_join_times[1][0], 31)
        await activity.handle_voice_state_update(member, other, nowhere)
        self.assertEqual(activity._vc_join_times, {})
        record = activity.load_db()["1"]
        self.assertAlmostEqual(activity.sum_stat_by_channel(record, "voice")["30"], 90, delta=5)
        self.assertIn("last_voice", record)

    async def test_missed_voice_updates_are_reconciled(self):
        join = datetime.now(timezone.utc) - timedelta(seconds=60)
        activity._vc_join_times.update({1: (30, join), 2: (30, join), 3: (31, join)})
        guild = NS(voice_channels=[NS(id=31, members=[make_member(2), make_member(3)])])
        client = Mock(guilds=[guild], wait_until_ready=AsyncMock(), is_closed=Mock(side_effect=[False, True]))
        self.patch(activity, _client=client)
        with patch("asyncio.sleep", no_sleep):
            await activity.reconcile_vc_loop()
        self.assertEqual({user: room for user, (room, _) in activity._vc_join_times.items()}, {2: 31, 3: 31})
        self.assertEqual(set(activity.load_db()), {"1", "2"})

    async def leave(self, entries=(), error=None):
        guild = Mock(audit_logs=Mock(side_effect=error, return_value=aiter_of(entries)))
        with patch("asyncio.sleep", no_sleep):
            await activity.handle_member_remove(make_member(guild=guild))
        return activity.load_db()["1"]["leave_reason"]

    async def test_leave_reasons(self):
        now = datetime.now(timezone.utc)
        kick = NS(target=NS(id=1), created_at=now)
        old_kick = NS(target=NS(id=1), created_at=now - timedelta(days=1))
        self.assertEqual(await self.leave(), "left")
        self.assertEqual(await self.leave([kick]), "kicked")
        self.assertEqual(await self.leave([old_kick]), "left")
        self.assertEqual(await self.leave(error=http_error(503)), "left")
        await activity.handle_member_ban(None, NS(id=1))
        self.assertEqual(await self.leave(), "banned")

    async def test_catch_up_records_history(self):
        reaction = Mock(users=Mock(return_value=aiter_of([make_member(2), make_member(5, bot=True)])))
        messages = [
            NS(author=make_member(1), created_at=NOW, reactions=[reaction]),
            NS(author=make_member(5, bot=True), created_at=NOW, reactions=[]),
        ]
        guild = NS(
            text_channels=[
                Mock(id=3, history=Mock(side_effect=forbidden())),
                Mock(id=2, history=Mock(return_value=aiter_of(messages))),
            ],
            voice_channels=[NS(id=30, members=[make_member(4)])],
        )
        self.patch(activity, _client=NS(guilds=[guild]))
        await activity.catch_up()
        db = activity.load_db()
        self.assertEqual(set(db), {"1", "2", "4"})
        self.assertEqual(activity.sum_stat(db["2"], "reactions"), 1)
        self.assertEqual(activity._vc_join_times[4][0], 30)

    async def test_catch_up_skips_counted_messages(self):
        newest = NOW - timedelta(hours=1)
        channel = Mock(id=2, history=Mock(return_value=aiter_of([])))
        guild = NS(text_channels=[channel], voice_channels=[])
        self.patch(activity, _client=NS(guilds=[guild]), _newest_recorded=newest.isoformat())
        await activity.catch_up()
        self.assertEqual(channel.history.call_args.kwargs["after"], newest)

    def test_newest_message_is_read_at_setup(self):
        activity.save_db({"_meta": {}, "1": {"last_message": OLD}, "2": {"last_message": NOW.isoformat()}})
        self.patch(activity, _client=None)
        activity.setup(Mock())
        self.assertEqual(activity._newest_recorded, NOW.isoformat())

    async def test_on_ready_runs_once_and_survives_status_error(self):
        mocks = {name: AsyncMock() for name in ("catch_up", "reconcile_vc_loop", "inactive_role_loop")}
        self.patch(activity, _started=False, ensure_status_message=AsyncMock(side_effect=forbidden()), **mocks)
        await activity.on_ready()
        await activity.on_ready()
        for mock in mocks.values():
            mock.assert_called_once()

    async def test_inactive_loop_survives_errors(self):
        mark = AsyncMock(side_effect=[RuntimeError("x"), []])
        client = Mock(wait_until_ready=AsyncMock(), is_closed=Mock(side_effect=[False, False, True]))
        self.patch(activity, _client=client, mark_inactive_members=mark)
        with patch("asyncio.sleep", no_sleep):
            await activity.inactive_role_loop()
        self.assertEqual(mark.await_count, 2)

    async def test_status_message_is_only_reposted_when_missing(self):
        channel = Mock(send=AsyncMock(return_value=NS(id=60)), fetch_message=AsyncMock())
        self.patch(activity, _client=Mock(get_channel=Mock(return_value=channel)))
        await activity.ensure_status_message()
        await activity.ensure_status_message()
        channel.fetch_message.assert_awaited_once_with(60)
        channel.send.assert_awaited_once()
        channel.fetch_message.side_effect = not_found()
        await activity.ensure_status_message()
        self.assertEqual(channel.send.await_count, 2)

    def test_format_duration(self):
        for seconds, text in ((5, "5s"), (60, "1m"), (3600, "1h"), (3660, "1h 1m")):
            self.assertEqual(activity.format_duration(seconds), text)

    def test_stats_respect_date_range(self):
        data = {"messages": {"2026-01-01": {"2": 1}, "2026-01-03": {"2": 2, "3": 4}}}
        self.assertEqual(activity.sum_stat(data, "messages", "2026-01-02"), 6)
        self.assertEqual(activity.sum_stat_by_channel(data, "messages"), {"2": 3, "3": 4})
        self.assertEqual(activity.days_with_stat(data, "messages"), [("2026-01-03", 6), ("2026-01-01", 1)])


class AdminCommands(TestCase):
    def setUp(self):
        today = datetime.now(timezone.utc).date().isoformat()
        activity.save_db({
            "_meta": {},
            "1": {
                "last_message": NOW.isoformat(),
                "messages": {today: {"2": 3}},
                "reactions": {today: {"2": 1}},
                "voice": {today: {"30": 3600}},
            },
            "2": {
                "left_at": NOW.isoformat(),
                "leave_reason": "kicked",
                "display_name": "Gone",
                "last_seen": OLD,
                "last_message": NOW.isoformat(),
            },
        })
        self.guild = Mock(get_member=Mock(return_value=make_member()), get_channel=Mock(return_value=None))

    async def run_command(self, command, *args, admin=True):
        interaction = make_interaction(make_member(9, [Role(20)] if admin else []), self.guild)
        await command.callback(interaction, *args)
        return interaction

    async def embed_text(self, command, *args):
        interaction = await self.run_command(command, *args)
        return interaction.response.send_message.await_args.kwargs["embed"].description

    async def test_members_without_the_role_are_refused(self):
        mark, sync = AsyncMock(), AsyncMock()
        self.patch(activity, mark_inactive_members=mark)
        self.patch(vrchat, sync_adult_roles=sync)
        for command, *args in (
            (activity.inactive_command,),
            (activity.left_command,),
            (activity.stats_command, make_member()),
            (activity.vcstats_command,),
            (activity.checkinactive_command,),
            (vrchat.checkadult_command,),
            (vrchat.vrclinkadmin_command, make_member(), USER_A),
        ):
            with self.subTest(command.name):
                interaction = await self.run_command(command, *args, admin=False)
                self.assertIn("don't have permission", reply_text(interaction))
        mark.assert_not_awaited()
        sync.assert_not_awaited()

    async def test_inactive_and_left_lists(self):
        listed = await self.embed_text(activity.inactive_command)
        self.assertIn("user1", listed)
        self.assertNotIn("Gone", listed)
        left = await self.embed_text(activity.left_command)
        self.assertIn("👢 **Gone**", left)
        self.assertIn(f"last active <t:{int(NOW.timestamp())}:R>", left)
        self.assertNotIn("user1", left)

    async def test_stats(self):
        text = await self.embed_text(activity.stats_command, make_member(), 14)
        for part in ("**3** msgs", "**1** reactions", "**1h** voice"):
            self.assertIn(part, text)
        self.assertIn("No activity", await self.embed_text(activity.stats_command, make_member(3), 14))

    async def test_vcstats(self):
        self.assertIn("1h (1 user)", await self.embed_text(activity.vcstats_command))
        self.assertIn("1h", await self.embed_text(activity.vcstats_command, make_member(), 7))
        self.assertIn("No voice time", await self.embed_text(activity.vcstats_command, make_member(3)))

    async def test_empty_lists(self):
        activity.save_db({})
        self.assertIn("No activity", await self.embed_text(activity.inactive_command))
        self.assertIn("No members", await self.embed_text(activity.left_command))
        self.assertIn("No voice", await self.embed_text(activity.vcstats_command))

    async def test_paging(self):
        view = activity.PageView(list(range(activity.PAGE_SIZE + 1)), lambda entries, page: page)
        self.assertTrue(view.prev_btn.disabled)
        interaction = make_interaction(make_member())
        await view.next_btn.callback(interaction)
        self.assertEqual(interaction.response.edit_message.await_args.kwargs["embed"], 1)
        self.assertTrue(view.next_btn.disabled)
        await view.prev_btn.callback(interaction)
        self.assertEqual(view.page, 0)

    async def test_checkinactive(self):
        self.assertEqual(activity.checkinactive_command.get_parameter("days").min_value, 7)
        mark = AsyncMock(side_effect=[[make_member()], []])
        self.patch(activity, mark_inactive_members=mark)
        self.assertIn("user1", reply_text(await self.run_command(activity.checkinactive_command, 30)))
        mark.assert_awaited_once_with(30)
        self.assertIn("No members", reply_text(await self.run_command(activity.checkinactive_command)))


class BotHelpers(TestCase):
    def test_commands_are_registered(self):
        self.assertEqual({command.name for command in bot.client.tree.get_commands()}, {
            "role", "importrole", "inactive", "left", "stats", "vcstats", "checkinactive", "imback",
            "vrcjoin", "vrcunlink", "vrclinkadmin", "checkadult",
        })

    def test_has_media(self):
        def message(content="", attachments=(), snapshots=()):
            return NS(content=content, attachments=attachments, message_snapshots=snapshots)

        self.assertFalse(bot.has_media(message("hi")))
        self.assertTrue(bot.has_media(message("https://example.com")))
        self.assertTrue(bot.has_media(message(attachments=["image"])))
        self.assertTrue(bot.has_media(message(snapshots=[message(attachments=["image"])])))
        self.assertFalse(bot.has_media(message(snapshots=[message("hi")])))

    def test_parse_color(self):
        self.assertEqual(bot.parse_color(" #FF0000 ").value, 0xFF0000)
        self.assertEqual(bot.parse_color("00ff00").value, 0x00FF00)
        for bad in ("", "#FFF", "GGGGGG", "#1234567"):
            self.assertIsNone(bot.parse_color(bad))

    def test_booster_and_moderator_checks(self):
        self.assertFalse(bot.member_is_booster(make_member()))
        self.assertTrue(bot.member_is_booster(make_member(premium_since=NOW)))
        self.assertTrue(bot.member_is_booster(make_member(roles=[Role(21)])))
        self.assertFalse(bot.member_is_moderator(make_member()))
        self.assertTrue(bot.member_is_moderator(make_member(roles=[Role(20)])))
        self.assertTrue(bot.member_is_moderator(make_member(guild_permissions=NS(administrator=True))))

    async def test_discord_retry(self):
        flaky = AsyncMock(side_effect=[http_error(503), "ok"])
        self.assertEqual(await bot.discord_retry(flaky, delay=0), "ok")
        for error, attempts in ((http_error(503), 3), (forbidden(), 1)):
            call = AsyncMock(side_effect=error)
            with self.assertRaises(discord.HTTPException):
                await bot.discord_retry(call, delay=0)
            self.assertEqual(call.await_count, attempts)

    async def test_commands_sync_per_guild_before_global_clear(self):
        tree = Mock(sync=AsyncMock(return_value=[]))
        await bot.RoleManagerBot.setup_hook(NS(tree=tree))
        self.assertEqual([call[0] for call in tree.mock_calls if not call[0].startswith("__")][:2], ["copy_global_to", "sync"])
        self.assertEqual(tree.copy_global_to.call_args.kwargs["guild"].id, 1)
        tree.clear_commands.assert_called_once_with(guild=None)
        self.assertEqual(tree.sync.await_args_list[-1].kwargs, {})

    async def test_on_ready_starts_everything(self):
        bot.save_warned_users({3})
        loops = {
            name: Mock(is_running=Mock(side_effect=[False, True]))
            for name in ("cleanup_voice_channels", "reconcile_booster_roles")
        }
        self.patch(bot, client=Mock(), _warned_users=set(), **loops)
        self.patch(activity, on_ready=AsyncMock())
        self.patch(vrchat, on_ready=AsyncMock())
        await bot.on_ready()
        await bot.on_ready()  # a reconnect must not start the loops twice
        for loop in loops.values():
            loop.start.assert_called_once()
        self.assertEqual(bot._warned_users, {3})
        activity.on_ready.assert_called()
        vrchat.on_ready.assert_called()

    async def test_error_handlers(self):
        with patch("traceback.print_exc") as print_exc:
            await bot.on_error("on_message")
        print_exc.assert_called_once()
        interaction = make_interaction(make_member())
        interaction.response.is_done = Mock(return_value=False)
        await bot.on_app_command_error(interaction, Exception("x"))
        self.assertIn("unexpected error", reply_text(interaction))

    def test_failed_save_keeps_old_file(self):
        bot.save_booster_roles({1: 2})
        with patch("pathlib.Path.write_text", side_effect=OSError("disk full")), self.assertRaises(OSError):
            bot.save_booster_roles({})
        self.assertEqual(bot.load_booster_roles(), {1: 2})


class BoosterRoles(TestCase):
    def setUp(self):
        bot.save_booster_roles({})
        self.roles = {}
        self.guild = Mock(id=1, owner_id=0, get_role=self.roles.get, edit_role_positions=AsyncMock())
        self.guild.create_role = AsyncMock(side_effect=self.create)
        self.booster = make_member(premium_since=NOW, guild=self.guild)

    async def create(self, name, color, hoist):
        await asyncio.sleep(0)  # lets a simultaneous /role run, as the real request would
        role = Role(100 + len(self.roles), name)
        self.roles[role.id] = role
        return role

    async def role(self, caller, name=None, color=None, user=None):
        interaction = make_interaction(caller, self.guild)
        await bot.set_role.callback(interaction, name, color, user)
        return reply_text(interaction)

    async def import_role(self, position=1, caller_roles=(Role(20),)):
        """Import a role at `position` as a caller whose top role is at 5."""
        user = make_member(roles=caller_roles, top_role=Role(0, position=5))
        await bot.import_role.callback(make_interaction(user, self.guild), user, Role(7, position=position))
        return user.add_roles.await_count, bot.load_booster_roles()

    async def test_create_then_update(self):
        self.assertIn("created", await self.role(self.booster, "Cool", "#FF0000"))
        self.assertEqual(bot.load_booster_roles(), {1: 100})
        self.assertIn(self.roles[100], self.booster.roles)
        self.assertIn("updated", await self.role(self.booster, name="New"))
        self.assertEqual(self.roles[100].edit.await_args.kwargs["name"], "New")
        self.assertIn("unchanged", await self.role(self.booster))
        self.assertEqual(self.guild.create_role.await_count, 1)

    async def test_deleted_role_is_recreated(self):
        bot.save_booster_roles({1: 999})
        self.assertIn("no longer exists", await self.role(self.booster, name="Cool"))
        await self.role(self.booster, "Cool", "#FF0000")
        self.assertEqual(bot.load_booster_roles(), {1: 100})

    async def test_simultaneous_creates_are_both_saved(self):
        other = make_member(2, premium_since=NOW)
        await asyncio.gather(self.role(self.booster, "A", "#FF0000"), self.role(other, "B", "#FF0000"))
        self.assertEqual(set(bot.load_booster_roles()), {1, 2})

    async def test_role_rejections(self):
        self.assertIn("must be a server booster", await self.role(make_member(), "A", "#FF0000"))
        self.assertIn("don't have permission", await self.role(self.booster, "A", "#FF0000", make_member(2)))
        self.assertIn("Invalid color", await self.role(self.booster, "A", "red"))
        self.assertIn("100 characters", await self.role(self.booster, "A" * 101, "#FF0000"))
        self.assertIn("both a name and colour", await self.role(self.booster, "A"))
        self.guild.create_role.assert_not_awaited()

    async def test_moderator_sets_role_for_booster(self):
        await self.role(make_member(9, [Role(20)]), "A", "#FF0000", self.booster)
        self.assertEqual(bot.load_booster_roles(), {1: 100})

    async def test_refused_create_saves_nothing(self):
        self.guild.create_role.side_effect = forbidden()
        self.assertIn("permission to create", await self.role(self.booster, "A", "#FF0000"))
        self.assertEqual(bot.load_booster_roles(), {})

    async def test_importrole_respects_role_order(self):
        self.assertEqual(await self.import_role(5), (0, {}))
        self.assertEqual(await self.import_role(4), (1, {1: 7}))
        bot.save_booster_roles({})
        self.guild.owner_id = 1
        self.assertEqual(await self.import_role(9), (1, {1: 7}))

    async def test_importrole_rejections(self):
        self.assertEqual(await self.import_role(caller_roles=()), (0, {}))
        with patch.object(Role, "is_assignable", return_value=False):
            self.assertEqual(await self.import_role(), (0, {}))
        bot.save_booster_roles({1: 6})
        self.assertEqual(await self.import_role(), (0, {1: 6}))

    async def test_failed_import_is_not_saved(self):
        self.patch(bot, discord_retry=AsyncMock(side_effect=forbidden()))
        self.assertEqual(await self.import_role(), (0, {}))

    async def test_autocomplete(self):
        self.roles[100] = Role(100, "Cool")
        bot.save_booster_roles({1: 100})
        interaction = Mock(user=self.booster, guild=self.guild, namespace=NS())
        self.assertEqual([c.value for c in await bot.autocomplete_role_name(interaction, "co")], ["Cool"])
        self.assertEqual(await bot.autocomplete_role_name(interaction, "zzz"), [])
        self.assertEqual([c.value for c in await bot.autocomplete_role_color(interaction, "")], ["#FF0000"])
        interaction.user = make_member(2)
        self.assertEqual(await bot.autocomplete_role_name(interaction, ""), [])

    async def test_oldest_booster_sits_highest(self):
        self.roles.update({22: Role(22, position=10), 100: Role(100), 101: Role(101), 102: Role(102)})
        members = {1: make_member(1, premium_since=NOW), 2: make_member(2, premium_since=NOW - timedelta(days=9))}
        self.guild.get_member = members.get
        await bot.reorder_booster_roles(self.guild, {1: 100, 2: 101, 3: 102, 4: 999})
        positions = self.guild.edit_role_positions.await_args.kwargs["positions"]
        self.assertEqual({role.id: position for role, position in positions.items()}, {101: 9, 100: 8, 102: 7})

    async def test_role_is_removed_only_from_lapsed_boosters(self):
        role = self.roles[100] = Role(100)
        bot.save_booster_roles({1: 100})
        honorary = make_member(roles=[role, Role(21)], guild=self.guild)
        await bot.on_member_update(self.booster, honorary)
        self.assertIn(role, honorary.roles)
        lapsed = make_member(roles=[role], guild=self.guild)
        await bot.on_member_update(self.booster, lapsed)
        self.assertEqual(lapsed.roles, [])
        self.assertEqual(bot.load_booster_roles(), {1: 100})

    async def test_reconciliation_survives_discord_errors(self):
        first, second = Role(100), Role(101)
        self.roles.update({100: first, 101: second})
        first.hoist = False
        first.edit.side_effect = http_error(503)
        bot.save_booster_roles({1: 100, 2: 101})
        members = {1: make_member(1, [first]), 2: make_member(2, [second])}
        members[1].remove_roles.side_effect = http_error(503)
        self.guild.get_member = members.get
        self.patch(bot, client=NS(guilds=[self.guild]))
        await bot._run_booster_role_reconciliation()
        self.assertEqual(members[2].roles, [])


class Messages(TestCase):
    def setUp(self):
        activity.save_db({})
        self.client = Mock(user=NS(id=9), fetch_channel=AsyncMock())
        self.patch(bot, client=self.client, _warned_users=set())

    def message(self, channel_id=2, content="", **fields):
        defaults = dict(
            id=3, type=discord.MessageType.default, content=content, attachments=[], message_snapshots=[],
            channel=Mock(id=channel_id, send=AsyncMock()), guild=NS(id=1), author=make_member(), created_at=NOW,
            delete=AsyncMock(), add_reaction=AsyncMock(),
        )
        return NS(**(defaults | fields))

    async def test_media_channel(self):
        text = self.message(content="hi")
        await bot.on_message(text)
        text.delete.assert_awaited_once()
        text.channel.send.assert_awaited_once()
        link = self.message(content="https://example.com")
        await bot.on_message(link)
        link.delete.assert_not_awaited()
        link.add_reaction.assert_awaited_once_with("🧵")

    async def test_other_messages_are_left_alone(self):
        for message in (
            self.message(4, "hi"),
            self.message(content="hi", guild=None),
            self.message(content="hi", author=self.client.user),
        ):
            await bot.on_message(message)
            message.delete.assert_not_awaited()

    async def test_edits(self):
        text = self.message(content="hi")
        await bot.on_message_edit(None, text)
        text.delete.assert_awaited_once()
        for kept in (self.message(content="https://example.com"), self.message(content="hi", guild=None)):
            await bot.on_message_edit(None, kept)
            kept.delete.assert_not_awaited()

    async def test_thread_announcement_is_deleted(self):
        announcement = self.message(type=discord.MessageType.thread_created)
        await bot.on_message(announcement)
        announcement.delete.assert_awaited_once()

    async def test_inactive_channel_is_kept_clear(self):
        message = self.message(50, "hi")
        await bot.on_message(message)
        message.delete.assert_awaited_once()
        self.assertEqual(activity.load_db(), {})

    async def test_voice_warning_is_sent_once(self):
        first, second = self.message(30, "hi"), self.message(30, "hi")
        await bot.on_message(first)
        await bot.on_message(second)
        first.channel.send.assert_awaited_once()
        second.channel.send.assert_not_awaited()
        self.assertEqual(bot.load_warned_users(), {1})

    async def test_deleting_a_message_deletes_its_thread(self):
        payload = NS(guild_id=1, channel_id=2, message_id=3)
        thread = Mock(spec=discord.Thread, parent_id=2, delete=AsyncMock())
        self.client.fetch_channel.return_value = thread
        await bot.on_raw_message_delete(payload)
        thread.delete.assert_awaited_once()
        # None of these may delete anything else.
        await bot.on_raw_message_delete(NS(guild_id=1, channel_id=4, message_id=3))
        thread.parent_id = 4
        await bot.on_raw_message_delete(payload)
        self.client.fetch_channel.side_effect = not_found()
        await bot.on_raw_message_delete(payload)
        thread.delete.assert_awaited_once()

    async def test_voice_cleanup(self):
        def old_message(id, days):
            return NS(id=id, created_at=datetime.now(timezone.utc) - timedelta(days=days), delete=AsyncMock())

        recent, ancient = [old_message(i, 3) for i in range(101)], old_message(500, 20)
        channel = Mock(history=Mock(return_value=aiter_of([*recent, ancient])))
        self.client.get_channel = Mock(return_value=channel)
        self.client.http = NS(delete_message=AsyncMock(), delete_messages=AsyncMock())
        with patch("asyncio.sleep", no_sleep):
            await bot._run_voice_cleanup()
        before = channel.history.call_args.kwargs["before"].created_at
        self.assertAlmostEqual((datetime.now(timezone.utc) - before).total_seconds(), 48 * 3600, delta=60)
        self.client.http.delete_messages.assert_awaited_once_with(30, list(range(100)))
        self.client.http.delete_message.assert_awaited_once_with(30, 100)
        ancient.delete.assert_awaited_once()

    async def test_voice_cleanup_continues_after_a_failing_channel(self):
        broken = Mock(history=Mock(side_effect=http_error(503)))
        working = Mock(history=Mock(return_value=aiter_of([])))
        self.patch(bot, VOICE_TEXT_CHANNELS=[1, 2, 3])
        self.client.get_channel = {2: broken, 3: working}.get
        await bot._run_voice_cleanup()
        working.history.assert_called_once()

    async def test_vrchat_removal_runs_even_if_activity_fails(self):
        removed = AsyncMock()
        self.patch(activity, handle_member_remove=AsyncMock(side_effect=RuntimeError))
        self.patch(vrchat, handle_member_remove=removed)
        with self.assertRaises(RuntimeError):
            await bot.on_member_remove(make_member())
        removed.assert_awaited_once()


class Threads(TestCase):
    def setUp(self):
        activity.save_db({})
        self.thread = Mock(spec=discord.Thread, id=3, delete=AsyncMock())
        self.message = NS(
            id=3, thread=None, author=make_member(), attachments=[NS(content_type="image/png", url="u")],
            create_thread=AsyncMock(return_value=self.thread), clear_reaction=AsyncMock(), add_reaction=AsyncMock(),
        )
        channel = NS(fetch_message=AsyncMock(return_value=self.message))
        self.title = Mock(return_value="Nice Dog")
        self.patch(
            bot,
            client=Mock(user=NS(id=9), get_channel=Mock(return_value=channel)),
            get_image_title=self.title,
            _threads_awaiting_reply=set(),
        )

    async def react(self, emoji="🧵", channel_id=2, user_id=1):
        """Returns how many idle timers were started."""
        payload = NS(
            emoji=emoji, channel_id=channel_id, user_id=user_id, guild_id=1, message_id=3, member=make_member()
        )
        with patch.object(bot, "_delete_thread_if_no_reply", AsyncMock()) as timer:
            await bot.on_raw_reaction_add(payload)
        return timer.call_count

    def thread_name(self):
        return self.message.create_thread.await_args.kwargs["name"]

    async def test_thread_gets_image_title(self):
        self.assertEqual(await self.react(), 1)
        self.assertEqual(self.thread_name(), "Nice Dog")
        self.message.clear_reaction.assert_awaited_once_with("🧵")
        self.assertIn(3, bot._threads_awaiting_reply)

    async def test_title_failure_falls_back_to_author(self):
        self.title.side_effect = RuntimeError("no credits")
        await self.react()
        self.assertEqual(self.thread_name(), "user1 (3)")

    async def test_unusable_titles(self):
        self.title.return_value = "x" * 150
        await self.react()
        self.assertEqual(self.thread_name(), "x" * 100)
        self.title.return_value = ""
        await self.react()
        self.assertEqual(self.thread_name(), "user1 (3)")

    async def test_non_image_uses_author(self):
        self.message.attachments = [NS(content_type="video/mp4", url="u")]
        await self.react()
        self.title.assert_not_called()
        self.assertEqual(self.thread_name(), "user1 (3)")

    async def test_title_request_runs_off_the_event_loop(self):
        self.title.side_effect = lambda _: threading.current_thread().name
        await self.react()
        self.assertNotIn(threading.current_thread().name, self.thread_name())

    async def test_ignored_reactions(self):
        await self.react(emoji="👍")
        await self.react(channel_id=4)
        await self.react(user_id=9)
        self.message.thread = self.thread
        await self.react()
        self.title.assert_not_called()
        self.message.create_thread.assert_not_awaited()

    async def test_creation_errors(self):
        self.message.create_thread.side_effect = http_error(400, 160004)
        self.assertEqual(await self.react(), 0)  # a simultaneous reaction won
        self.message.create_thread.side_effect = http_error(500)
        with self.assertRaises(discord.HTTPException):
            await self.react()

    async def test_reply_while_clearing_reaction_is_noticed(self):
        async def reply(_):
            await bot.on_message(NS(
                id=4, type=discord.MessageType.default, channel=self.thread, guild=None,
                author=make_member(), created_at=NOW,
            ))

        self.message.clear_reaction.side_effect = reply
        await self.react()
        self.assertNotIn(3, bot._threads_awaiting_reply)

    async def test_only_idle_threads_are_deleted(self):
        with patch("asyncio.sleep", no_sleep):
            await bot._delete_thread_if_no_reply(self.thread, self.message)
            self.thread.delete.assert_not_awaited()
            bot._threads_awaiting_reply.add(3)
            await bot._delete_thread_if_no_reply(self.thread, self.message)
        self.thread.delete.assert_awaited_once()
        self.message.add_reaction.assert_awaited_once_with("🧵")


class Departed(TestCase):
    """A mistake here kicks people out of the VRChat group."""

    def setUp(self):
        self.guild = Mock(get_member=Mock(return_value=None))
        self.guild.fetch_member = AsyncMock(side_effect=http_error(404, 10007, discord.NotFound))
        self.client = Mock(get_guild=Mock(return_value=self.guild))
        self.kick = AsyncMock(return_value=(True, ""))
        self.patch(vrchat, _client=self.client, kick_from_group=self.kick)
        vrchat.save_links({"links": {"1": link_to(USER_A)}, "pending": {}})

    async def sweep(self):
        """Returns (number of kicks, whether the link is still there)."""
        await vrchat.remove_departed_members()
        return self.kick.await_count, "1" in vrchat.load_links()["links"]

    async def test_departed_member_is_kicked_and_unlinked(self):
        self.assertEqual(await self.sweep(), (1, False))

    async def test_failed_kick_keeps_link_for_retry(self):
        self.kick.return_value = (False, "down")
        self.assertEqual(await self.sweep(), (1, True))
        self.kick.side_effect = TimeoutError
        self.assertEqual(await self.sweep(), (2, True))

    async def test_present_member_is_kept(self):
        self.guild.fetch_member.side_effect = None
        self.assertEqual(await self.sweep(), (0, True))
        self.guild.get_member.return_value = make_member()
        self.assertEqual(await self.sweep(), (0, True))

    async def test_discord_error_kicks_nobody(self):
        self.guild.fetch_member.side_effect = http_error(503)
        self.assertEqual(await self.sweep(), (0, True))

    async def test_missing_guild_kicks_nobody(self):
        self.client.get_guild.return_value = None
        self.assertEqual(await self.sweep(), (0, True))

    async def test_leaving_kicks_and_drops_pending_invite(self):
        vrchat.save_links({"links": {"1": link_to(USER_A)}, "pending": {"1": link_to(USER_B)}})
        await vrchat.handle_member_remove(make_member())
        self.kick.assert_awaited_once_with(USER_A)
        self.assertEqual(vrchat.load_links(), {"links": {}, "pending": {}})

    async def test_account_still_linked_to_someone_else_is_not_kicked(self):
        vrchat.save_links({"links": {"1": link_to(USER_A), "2": link_to(USER_A)}, "pending": {}})
        await vrchat.handle_member_remove(make_member())
        self.kick.assert_not_awaited()
        self.assertEqual(list(vrchat.load_links()["links"]), ["2"])


class VRChatLoops(TestCase):
    async def test_loops_survive_errors(self):
        for loop, job in (("departed_loop", "remove_departed_members"), ("adult_role_loop", "sync_adult_roles")):
            with self.subTest(loop), patch("asyncio.sleep", no_sleep):
                run = AsyncMock(side_effect=[RuntimeError("x"), 0])
                client = Mock(wait_until_ready=AsyncMock(), is_closed=Mock(side_effect=[False, False, True]))
                self.patch(vrchat, _client=client, **{job: run})
                await getattr(vrchat, loop)()
                self.assertEqual(run.await_count, 2)


class Invites(TestCase):
    def setUp(self):
        self.cancel = AsyncMock()
        self.patch(
            vrchat, POLL_INTERVAL_SECONDS=0, cancel_invite=self.cancel, _sync_one_adult_role=AsyncMock()
        )

    async def poll(self, member_checks, age_seconds=0, db=None):
        """Poll an invite, optionally after its pending entry was replaced by `db`."""
        invited_at = (datetime.now(timezone.utc) - timedelta(seconds=age_seconds)).isoformat()
        pending = {**link_to(USER_A), "invited_at": invited_at}
        vrchat.save_links(db or {"links": {}, "pending": {"1": pending}})
        interaction = make_interaction(make_member())
        self.patch(vrchat, is_group_member=AsyncMock(side_effect=member_checks))
        await vrchat._poll_invite_acceptance(interaction, 1, pending)
        self.assertEqual(vrchat.load_links()["pending"], {})
        return reply_text(interaction)

    async def test_network_error_does_not_stop_polling(self):
        self.assertIn("Linked to", await self.poll([TimeoutError(), False, True]))
        self.assertEqual(vrchat.load_links()["links"]["1"]["vrc_user_id"], USER_A)
        self.cancel.assert_not_awaited()

    async def test_expired_invite_is_cancelled(self):
        self.assertIn("didn't accept", await self.poll([False], age_seconds=9999))
        self.assertEqual(vrchat.load_links()["links"], {})
        self.cancel.assert_awaited_once_with(USER_A)

    async def test_invite_accepted_during_restart_still_links(self):
        await self.poll([True], age_seconds=9999)
        self.assertIn("1", vrchat.load_links()["links"])

    async def test_withdrawn_invite_is_cancelled(self):
        self.assertEqual(await self.poll([False], db={"links": {}, "pending": {}}), "")
        self.cancel.assert_awaited_once_with(USER_A)

    async def test_invite_reused_by_admin_link_stays_valid(self):
        await self.poll([False], db={"links": {"1": link_to(USER_A)}, "pending": {}})
        self.cancel.assert_not_awaited()


class VRChatCommands(TestCase):
    def setUp(self):
        vrchat.save_links({"links": {}, "pending": {}})
        self.adult = Role(40)
        self.user = make_member()
        self.admin = make_member(9, [Role(20)])
        self.guild = Mock(get_role={40: self.adult}.get, get_member=Mock(return_value=self.user))
        self.profile = AsyncMock(return_value={"displayName": "A", "ageVerificationStatus": "18+"})
        self.in_group = AsyncMock(return_value=False)
        self.invite = AsyncMock(return_value=(True, ""))
        self.poll = AsyncMock()
        self.patch(
            vrchat,
            _client=NS(guilds=[self.guild]),
            get_vrc_user=self.profile,
            is_group_member=self.in_group,
            invite_to_group=self.invite,
            _poll_invite_acceptance=self.poll,
        )

    async def run_command(self, command, *args, user=None):
        interaction = make_interaction(user or self.user, self.guild)
        await command.callback(interaction, *args)
        return reply_text(interaction)

    async def test_join_sends_invite_without_linking(self):
        reply = await self.run_command(vrchat.vrcjoin_command, f"https://vrchat.com/home/user/{USER_A}")
        self.assertIn("Invite sent", reply)
        db = vrchat.load_links()
        self.assertEqual(db["links"], {})
        self.assertEqual(db["pending"]["1"]["vrc_user_id"], USER_A)
        self.poll.assert_called_once()

    async def test_join_rejections(self):
        join = vrchat.vrcjoin_command
        self.assertIn("Linking your VRChat account", await self.run_command(join))
        self.assertIn("Couldn't find a VRChat user ID", await self.run_command(join, "nonsense"))
        self.in_group.return_value = True
        self.assertIn("already in the group", await self.run_command(join, USER_A))
        self.in_group.return_value = False
        self.invite.return_value = (False, "nope")
        self.assertIn("nope", await self.run_command(join, USER_A))
        self.profile.return_value = None
        self.assertIn("Couldn't find a VRChat user with", await self.run_command(join, USER_A))
        self.assertEqual(vrchat.load_links(), {"links": {}, "pending": {}})

    async def test_join_when_linked_refreshes_name(self):
        vrchat.save_links({"links": {"1": link_to(USER_A, "Old")}, "pending": {}})
        self.assertIn("already linked to **A**", await self.run_command(vrchat.vrcjoin_command, USER_B))
        self.assertEqual(vrchat.load_links()["links"]["1"], link_to(USER_A, "A"))

    async def test_unlink(self):
        self.assertIn("not currently linked", await self.run_command(vrchat.vrcunlink_command))
        vrchat.save_links({"links": {"1": link_to(USER_A)}, "pending": {"1": link_to(USER_B)}})
        self.user.roles.append(self.adult)
        self.assertIn("been unlinked", await self.run_command(vrchat.vrcunlink_command))
        self.assertEqual(vrchat.load_links(), {"links": {}, "pending": {}})
        self.assertEqual(self.user.roles, [])

    async def test_admin_link_moves_account(self):
        vrchat.save_links({"links": {"2": link_to(USER_A)}, "pending": {"1": link_to(USER_B)}})
        reply = await self.run_command(vrchat.vrclinkadmin_command, self.user, USER_A, user=self.admin)
        self.assertIn("Linked", reply)
        db = vrchat.load_links()
        self.assertEqual(list(db["links"]), ["1"])
        self.assertEqual(db["pending"], {})
        self.invite.assert_awaited_once_with(USER_A)
        self.assertEqual(self.user.roles, [self.adult])

    async def test_adult_role_follows_badge(self):
        vrchat.save_links({"links": {"1": link_to(USER_A)}, "pending": {}})
        self.assertIn("1 role change", await self.run_command(vrchat.checkadult_command, user=self.admin))
        self.assertEqual(self.user.roles, [self.adult])
        self.profile.return_value = None  # VRChat is down, so leave the role alone
        self.assertEqual(await vrchat.sync_adult_roles(), 0)
        self.assertEqual(self.user.roles, [self.adult])
        self.profile.return_value = {"ageVerificationStatus": "verified"}
        self.assertEqual(await vrchat.sync_adult_roles(), 1)
        self.assertEqual(self.user.roles, [])

    async def test_commands_when_not_configured(self):
        self.patch(vrchat, CONFIGURED=False)
        for command, *args in (
            (vrchat.vrcjoin_command, USER_A),
            (vrchat.vrcunlink_command,),
            (vrchat.vrclinkadmin_command, self.user, USER_A),
            (vrchat.checkadult_command,),
        ):
            self.assertIn("isn't configured", await self.run_command(command, *args, user=self.admin))

    async def test_on_ready_runs_once_and_resumes_invites(self):
        vrchat.save_links({"links": {}, "pending": {"1": link_to(USER_A)}})
        departed, adult = AsyncMock(), AsyncMock()
        self.patch(
            vrchat, _started=False, _ensure_authed=AsyncMock(return_value=True),
            departed_loop=departed, adult_role_loop=adult,
        )
        await vrchat.on_ready()
        await vrchat.on_ready()
        departed.assert_called_once()
        adult.assert_called_once()
        self.poll.assert_called_once_with(None, 1, link_to(USER_A))


class VRChatAPI(TestCase):
    """Runs the real client code against scripted (status, body) replies."""

    def setUp(self):
        self.requests = []
        session = NS(
            request=self.request,
            get=lambda url, **_: self.request("GET", url),
            post=lambda url, **_: self.request("POST", url),
        )
        self.patch(vrchat, _authed=True, _get_session=AsyncMock(return_value=session))

    def request(self, method, url, **_):
        self.requests.append(f"{method} {url.removeprefix(vrchat.API_BASE)}")
        status, body = self.replies.pop(0)
        context = AsyncMock()
        context.__aenter__.return_value = NS(status=status, text=AsyncMock(return_value=json.dumps(body)))
        context.__aexit__.return_value = None
        return context

    async def test_only_member_status_counts(self):
        self.replies = [(200, {"membershipStatus": "invited"}), (200, {"membershipStatus": "member"}), (404, {})]
        self.assertEqual([await vrchat.is_group_member(USER_A) for _ in range(3)], [False, True, False])

    async def test_kick(self):
        self.replies = [(200, {}), (500, {"error": {"message": "down"}})]
        self.assertEqual(await vrchat.kick_from_group(USER_A), (True, ""))
        self.assertEqual(await vrchat.kick_from_group(USER_A), (False, "down"))

    async def test_kicking_a_non_member_cancels_their_invite(self):
        self.replies = [(404, {}), (200, {})]
        self.assertEqual(await vrchat.kick_from_group(USER_A), (True, ""))
        self.assertEqual(self.requests, [
            f"DELETE /groups/grp_x/members/{USER_A}", f"DELETE /groups/grp_x/invites/{USER_A}",
        ])

    async def test_invite(self):
        self.replies = [(200, {}), (400, {"error": "already invited"})]
        self.assertEqual(await vrchat.invite_to_group(USER_A), (True, ""))
        self.assertEqual(await vrchat.invite_to_group(USER_A), (False, "already invited"))

    async def test_expired_session_logs_in_again_with_2fa(self):
        self.replies = [
            (401, {}), (200, {"requiresTwoFactorAuth": ["totp"]}), (200, {"verified": True}),
            (200, {"displayName": "A"}),
        ]
        self.assertEqual(await vrchat.get_vrc_user(USER_A), {"displayName": "A"})
        self.assertEqual(self.requests[1:3], ["GET /auth/user", "POST /auth/twofactorauth/totp/verify"])

    async def test_failed_login(self):
        vrchat._authed = False
        self.replies = [(401, {}), (200, {"requiresTwoFactorAuth": ["totp"]}), (200, {"verified": False})]
        self.assertIsNone(await vrchat.get_vrc_user(USER_A))
        self.assertIsNone(await vrchat.get_vrc_user(USER_A))
        self.assertFalse(vrchat._authed)

    def test_parse_user_id(self):
        self.assertEqual(vrchat.parse_vrc_user_id(f" https://vrchat.com/home/user/{USER_A}?x=1"), USER_A)
        self.assertIsNone(vrchat.parse_vrc_user_id("usr_short"))


class Describe(unittest.TestCase):
    def title(self, content, source="https://example.com/a.png"):
        """Returns (title, image URL sent to OpenAI)."""
        with patch.object(describe, "OpenAI") as openai:
            create = openai.return_value.chat.completions.create
            create.return_value = NS(choices=[NS(message=NS(content=content))])
            title = describe.get_image_title(source)
        self.assertEqual(openai.call_args.kwargs["timeout"], 15)
        return title, create.call_args.kwargs["messages"][0]["content"][1]["image_url"]["url"]

    def test_title_is_cleaned(self):
        self.assertEqual(self.title('"Nice Dog" '), ("Nice Dog", "https://example.com/a.png"))

    def test_local_file_is_embedded(self):
        path = f"{_dir.name}/a.png"
        with open(path, "wb") as f:
            f.write(b"x")
        self.assertEqual(self.title("Dog", path)[1], "data:image/png;base64,eA==")

    def test_empty_title_is_an_error(self):
        with self.assertRaises(ValueError):
            self.title("")


if __name__ == "__main__":
    unittest.main()
