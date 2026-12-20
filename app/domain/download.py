"""Validated download policy used at the download boundary."""

from __future__ import annotations

from dataclasses import dataclass

from app.domain.capabilities import require_quality

# 下载失败的分类码：下载器负责如实分类，worker handler 只根据这些码决定
# 「内容事实跳过 / 确定性失败不重试 / 风控冷却 / 临时失败重试」。
DOWNLOAD_ERR_TOOL_MISSING = "download_tool_missing"
DOWNLOAD_ERR_DIR_UNCONFIGURED = "download_dir_unconfigured"
DOWNLOAD_ERR_NO_URL = "download_no_url"
DOWNLOAD_ERR_INVALID_CONTENT = "download_invalid_content"
DOWNLOAD_ERR_EMPTY_OUTPUT = "download_empty_output"
DOWNLOAD_ERR_HTTP = "download_http_error"
DOWNLOAD_ERR_RATE_LIMITED = "download_rate_limited"
DOWNLOAD_ERR_AUTH = "download_auth"
DOWNLOAD_ERR_NETWORK = "download_network_error"
DOWNLOAD_ERR_MERGE = "download_merge_failed"
DOWNLOAD_ERR_FAILED = "download_failed"


@dataclass(frozen=True)
class DownloadPolicy:
    quality: str = "best"

    def __post_init__(self) -> None:
        if self.quality not in ("best", "1080", "720", "audio"):
            raise ValueError(f"未知下载画质: {self.quality!r}")

    @property
    def audio_only(self) -> bool:
        return self.quality == "audio"

    @property
    def max_height(self) -> int | None:
        if self.quality == "1080":
            return 1080
        if self.quality == "720":
            return 720
        return None

    def validate_for(self, platform: str) -> None:
        require_quality(platform, self.quality)


def policy_for(platform: str, quality: str | None) -> DownloadPolicy:
    policy = DownloadPolicy(quality or "best")
    policy.validate_for(platform)
    return policy
