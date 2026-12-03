"""Summary extraction and file management."""

import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from .summary_config import SummarizationConfig


class SummaryManager:

    def __init__(self, config: Optional[SummarizationConfig] = None):
        self.config = config or SummarizationConfig()

    def save_multi_article_texts(
        self,
        articles_data: List[Dict[str, Any]],
        metadata: Dict[str, Any]
    ) -> str:
        """Save each article as a separate .txt file in a timestamped folder."""
        now = datetime.now()
        date_dir = self.config.output_path / now.strftime("%Y-%m-%d")
        timestamp = now.strftime("%H%M%S")
        folder = date_dir / f"{timestamp}_articles"
        folder.mkdir(parents=True, exist_ok=True)

        for idx, article in enumerate(articles_data, 1):
            title = article.get('title', f'Article {idx}')
            body = article.get('body', '')
            url = article.get('url', '')
            image_paths = article.get('images', [])

            safe_title = re.sub(r'[\\/*?:"<>|]', '', title)
            safe_title = safe_title.strip()[:80].strip()
            filename = f"{idx:02d}_{safe_title}.txt"

            lines = [
                f"Title: {title}",
                f"URL: {url}",
                "",
                body,
                "",
                "Images:",
            ]
            if image_paths:
                for img_path in image_paths:
                    lines.append(f"- {img_path}")
            else:
                lines.append("- (none)")

            (folder / filename).write_text("\n".join(lines), encoding='utf-8')

        return str(folder)


_summary_manager = None


def get_summary_manager(config: Optional[SummarizationConfig] = None) -> SummaryManager:
    global _summary_manager
    if _summary_manager is None:
        _summary_manager = SummaryManager(config)
    return _summary_manager
