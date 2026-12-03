import base64
import re


def clean_base64_for_logging(text):
    """Remove or truncate base64 image data for clean logging"""
    if isinstance(text, str):
        # Replace data URLs with placeholder
        if text.startswith("data:image"):
            return "[IMAGE_DATA]"
        # Truncate very long strings (likely base64)
        if len(text) > 500:
            return text[:200] + f"... [truncated {len(text)-200} chars]"
    elif isinstance(text, list):
        return [clean_base64_for_logging(item) for item in text]
    elif isinstance(text, dict):
        return {k: clean_base64_for_logging(v) for k, v in text.items()}
    return text


def is_image_path(text):
    # Checking if the input text ends with typical image file extensions
    image_extensions = (".jpg", ".jpeg", ".png", ".gif", ".bmp", ".tiff", ".tif")
    if text.endswith(image_extensions):
        return True
    else:
        return False


def encode_image(image_path):
    """Encode image file to base64."""
    with open(image_path, "rb") as image_file:
        return base64.b64encode(image_file.read()).decode("utf-8")




def extract_data(input_string, data_type):
    # Regular expression to extract content starting from '```python' until the end if there are no closing backticks
    pattern = f"```{data_type}" + r"(.*?)(```|$)"
    # Extract content
    # re.DOTALL allows '.' to match newlines as well
    matches = re.findall(pattern, input_string, re.DOTALL)
    # Return the first match if exists, trimming whitespace and ignoring potential closing backticks
    return matches[0][0].strip() if matches else input_string


def fix_malformed_json(json_str: str) -> str:
    """
    Attempt to fix common JSON formatting issues from LLM outputs.
    
    Common issues:
    1. Unescaped quotes inside string values: "I need to find the "Tin mới" section"
    2. Single quotes instead of double quotes
    3. Trailing commas
    """
    import json

    # First, try to parse as-is (using raw_decode to strip trailing text)
    try:
        decoder = json.JSONDecoder()
        # Find first JSON-starting character
        start = next((i for i, c in enumerate(json_str) if c in '{['), None)
        if start is not None:
            obj, end = decoder.raw_decode(json_str, start)
            return json.dumps(obj, ensure_ascii=False)
        json.loads(json_str)
        return json_str
    except (json.JSONDecodeError, StopIteration):
        pass
    
    # Try to fix unescaped quotes in string values
    # This regex finds string values and escapes internal quotes
    fixed = json_str
    
    # Replace common problematic patterns
    # Pattern: "key": "...unescaped "quoted" text..."
    # We need to be careful not to break the JSON structure
    
    # Strategy: Find each key-value pair and fix quotes in values
    try:
        # Find content between outer quotes for each value
        # Match pattern: "key": "value"
        def fix_value_quotes(match):
            key = match.group(1)
            value = match.group(2)
            # Escape any unescaped quotes in the value (quotes that aren't already escaped)
            # Replace " with \" but not if it's already \"
            fixed_value = re.sub(r'(?<!\\)"', '\\"', value)
            # But the first and last quote should NOT be escaped (they're the delimiters)
            # Actually, let's try a different approach - replace inner quotes with single quotes
            return f'"{key}": "{value.replace(chr(34), chr(39))}"'
        
        # Simple approach: replace double quotes inside values with single quotes
        # This is not perfect but handles the common case
        lines = fixed.split('\n')
        fixed_lines = []
        for line in lines:
            # Check if line has a string value with potential quote issues
            if '": "' in line:
                # Find the value part after ": "
                parts = line.split('": "', 1)
                if len(parts) == 2:
                    key_part = parts[0]
                    value_part = parts[1]
                    # Remove trailing ", or " or just "
                    if value_part.endswith('",'):
                        value_content = value_part[:-2]
                        suffix = '",'
                    elif value_part.endswith('"'):
                        value_content = value_part[:-1]
                        suffix = '"'
                    else:
                        value_content = value_part
                        suffix = ''
                    
                    # Replace inner double quotes with single quotes in the value
                    value_content = value_content.replace('"', "'")
                    line = f'{key_part}": "{value_content}{suffix}'
            fixed_lines.append(line)
        
        fixed = '\n'.join(fixed_lines)
        
        # Verify the fix worked
        json.loads(fixed)
        return fixed
    except Exception:
        # If fixing failed, return original and let caller handle the error
        return json_str


