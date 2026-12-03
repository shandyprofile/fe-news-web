"""OpenAI API wrapper for GPT-4o vision-language models."""

import os
import re
import time

import requests

from app.infrastructure.crawling.llm_utils import (
    clean_base64_for_logging, encode_image, is_image_path)


def run_oai_interleaved(messages: list, system: str, llm: str, api_key: str, max_tokens=256, temperature=0, enable_caching=True, verbose=True, image_detail: str = "high"):

    api_key = api_key or os.environ.get("OPENAI_API_KEY")
    if not api_key:
        raise ValueError("OPENAI_API_KEY is not set")

    headers = {"Content-Type": "application/json",
               "Authorization": f"Bearer {api_key}"}

    # Enable prompt caching for system message (saves 50% on cached tokens)
    # System prompt is static across iterations, perfect for caching
    final_messages = [{"role": "system", "content": system}]

    # image_url = "https://upload.wikimedia.org/wikipedia/commons/thumb/d/dd/Gfp-wisconsin-madison-the-nature-boardwalk.jpg/2560px-Gfp-wisconsin-madison-the-nature-boardwalk.jpg"
    if type(messages) == list:
        for item in messages:
            # print(f"[Planner Input] item: {clean_base64_for_logging(item)}")
            contents = []
            if isinstance(item, dict):
                raw_content = item.get("content", [])
                role = item.get("role", "user")

                # Normalize: string content → single-element list
                if isinstance(raw_content, str):
                    raw_content = [raw_content]

                for cnt in raw_content:
                    if isinstance(cnt, str):
                        # Check if it's already a data URL (base64 encoded image)
                        if cnt.startswith("data:image"):
                            content = {"type": "image_url", "image_url": {"url": cnt, "detail": image_detail}}
                        elif is_image_path(cnt):
                            base64_image = encode_image(cnt)
                            content = {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{base64_image}", "detail": image_detail}}
                        else:
                            content = {"type": "text", "text": cnt}
                    else:
                        content = {"type": "text", "text": str(cnt)}

                    contents.append(content)
                message = {"role": role, "content": contents}

            elif isinstance(item, str):
                # Check if it's already a data URL (base64 encoded image)
                if item.startswith("data:image"):
                    contents.append({"type": "image_url", "image_url": {"url": item, "detail": image_detail}})
                    message = {"role": "user", "content": contents}
                elif is_image_path(item):
                    base64_image = encode_image(item)
                    contents.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{base64_image}", "detail": image_detail}})
                    message = {"role": "user", "content": contents}
                else:
                    contents.append({"type": "text", "text": item})
                    message = {"role": "user", "content": contents}
                    
            else:  # str
                contents.append({"type": "text", "text": item})
                message = {"role": "user", "content": contents}
            
            final_messages.append(message)

    
    elif isinstance(messages, str):
        final_messages.append({"role": "user", "content": messages})

    if verbose:
        print("[Planner API Call] Sending to OpenAI:", [{"role": msg.get("role"), "content_items": len(msg.get("content", []))} for msg in final_messages])

    payload = {
        "model": llm,
        "messages": final_messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
    }

    # Enable prompt caching (supported by gpt-4o and gpt-4o-mini)
    # Mark cacheable content using special metadata
    if enable_caching and len(final_messages) > 1:
        # Cache the system prompt + initial task (static across iterations)
        # The last few messages (recent history + screenshot) remain uncached
        cache_boundary = min(2, len(final_messages) - 2)  # Cache system + first user message

        # Note: OpenAI's caching is automatic for repeated prefixes >1024 tokens
        # No special API parameter needed - it detects matching prefixes automatically
        pass

    # from IPython.core.debugger import Pdb; Pdb().set_trace()

    # Retry on 429 (rate-limit). OpenAI returns the wait hint in the
    # `Retry-After` header; we also fall back to the message text. Up to
    # 5 retries with exponential backoff keeps a slow burst from dropping
    # an entire batch of summaries.
    response = None
    for attempt in range(5):
        response = requests.post(
            "https://api.openai.com/v1/chat/completions", headers=headers, json=payload
        )
        if response.status_code != 429:
            break
        retry_after = response.headers.get("Retry-After")
        try:
            wait_s = float(retry_after) if retry_after else None
        except ValueError:
            wait_s = None
        if wait_s is None:
            try:
                msg = response.json().get("error", {}).get("message", "")
                match = re.search(r"try again in ([\d.]+)(ms|s)", msg or "")
                if match:
                    n = float(match.group(1))
                    wait_s = n / 1000.0 if match.group(2) == "ms" else n
            except Exception:
                wait_s = None
        wait_s = max(wait_s or 0, 1.5 * (2 ** attempt))  # backoff floor
        if verbose:
            print(f"[OpenAI 429] attempt {attempt+1}/5, sleeping {wait_s:.1f}s")
        time.sleep(wait_s)

    try:
        response_json = response.json()
        text = response_json['choices'][0]['message']['content']
        usage = response_json['usage']
        token_usage = int(usage['total_tokens'])

        # Log cache performance (if available in response)
        if 'prompt_tokens_details' in usage:
            cached_tokens = usage['prompt_tokens_details'].get('cached_tokens', 0)
            if cached_tokens > 0 and verbose:
                print(f"[Cache Hit] {cached_tokens} tokens cached (saved ~50% cost on cached portion)")

        return text, token_usage

    except Exception as e:
        try:
            response_json = response.json()
        except Exception:
            response_json = {"error": {"message": str(e)}}

        error_message = response_json.get("error", {}).get("message") or str(e)
        print(
            f"Error in OpenAI API call: {error_message}. "
            f"Response payload: {response_json}"
        )
        return error_message, 0
