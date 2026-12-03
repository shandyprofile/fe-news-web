"""Configuration for summarization feature."""

from dataclasses import dataclass
from pathlib import Path


@dataclass
class SummarizationConfig:
    """Configuration settings for summarization."""

    enabled: bool = True
    output_dir: str = "./tmp/outputs/summaries"
    min_summary_length: int = 50
    max_summary_length: int = 5000

    @property
    def output_path(self) -> Path:
        """Get the output directory as a Path object."""
        return Path(self.output_dir)
