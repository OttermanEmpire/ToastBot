#!/usr/bin/env python3
"""
Get a short title for an image using OpenAI's GPT Vision API.

Usage:
    python describe.py <image_path_or_url>

Requirements:
    pip install openai
"""

import base64
import os
import sys
from openai import OpenAI


def get_image_title(image_source: str) -> str:
    """Get a short title (5 words or less) for an image."""
    client = OpenAI(api_key=os.environ["OPENAI_API_KEY"], timeout=15)

    if image_source.startswith(("http://", "https://")):
        image_content = {
            "type": "image_url",
            "image_url": {"url": image_source, "detail": "low"},
        }
    else:
        with open(image_source, "rb") as f:
            base64_image = base64.b64encode(f.read()).decode("utf-8")

        ext = image_source.lower().split(".")[-1]
        media_type = "image/png" if ext == "png" else "image/jpeg"

        image_content = {
            "type": "image_url",
            "image_url": {"url": f"data:{media_type};base64,{base64_image}", "detail": "low"},
        }

    response = client.chat.completions.create(
        model="gpt-5.4-nano",
        messages=[
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Give a short title for this image in 5 words or less. Reply with only the title, nothing else."},
                    image_content,
                ],
            }
        ],
        # The GPT-5 family rejects `max_tokens` (use `max_completion_tokens`) and
        # rejects `temperature` outright — only the default is accepted.
        max_completion_tokens=32,
    )

    title = response.choices[0].message.content
    if not title:
        raise ValueError("Model returned an empty title")
    return title.strip().strip('"').strip("'")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print("Usage: python describe.py <image_path_or_url>")
        sys.exit(1)

    print(get_image_title(sys.argv[1]))
