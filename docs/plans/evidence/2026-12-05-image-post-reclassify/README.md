# 抖音图文帖被当视频下载 · 修复验收证据

对应总账条目 `SYNC-04`（`docs/known-issues.md`）。

验收脚本：`platform-api/scripts/acceptance_image_post_reclassify.py`
本目录产物：`report.json`（11 项检查全 PASS）+ `ip-01-scope-full.png`、`ip-02-assets-image-tab.png`。

## 缺陷是什么

2026-12-05 在做「全量 = 所有视频都下载」的补下载验收时，磁盘上出现了一份
`一些好用的Codex提示词分享...7691245712365324398.m4a`（2,605,647 B），
而它的 `download_status` 是 **`done`**、素材库把它显示成「视频已下载」。

那条内容 `7691245712365324398` 是抖音**图文帖**：

```
aweme_type = 68, media_type = 2, images = 9, duration = 0
video.play_addr.url_list[0] -> https://sf26-sign.douyinstatic.com/...  (背景音乐)
$ curl -sI "<那个地址>"
content-type: audio/mp4
content-length: 2605647
```

`app/modules/douyin.py:_aweme_to_item` 一律写 `content_type="video"` 并把
`_pick_play_url()` 塞进 `extra.download_url`，于是整条链路都以为它是视频。

## 修了什么

**1. 判据不能只认 `aweme_type`**（平台改一次枚举值就复发），要认"有没有真正的视频流"：

```python
def _has_video_stream(aw):
    # duration > 0，或者平台给了带 play_addr 的码率档 —— 图文帖两样都没有
def _is_image_post(aw):
    # 至少一张图带 URL（images: [{"url_list": []}] 这种占位不算）+ 没有视频流
```

图文帖 → `content_type="image"`、`extra.download_url=""`、封面取第一张图。
空直链是关键：`sync_service` 只在 `content_type == "video"` 时 `_ensure_download`，
worker 见直链才下，两道门都不会碰它。

**2. 历史误判要能被全量自己纠回来。** 只改抓取逻辑只能保证"今后不再误判"，
库里已经标成 `video` + `done` 的旧行会一直躺在那里。所以 `only_new=False` 的刷新路径
补了两件事：

- `content_type` 也刷（原来 `_REFRESH_FIELDS` 只有标题/URL/封面/作者名）；
- `extra` **逐 key 合并**而不是整体覆盖——小红书在 `extra` 里存自己抓的 `xsec_token`，
  整体覆盖会把它抹掉。

类型真的变了时，`_retire_misclassified_asset()` 把旧素材退回 `pending`、清空文件名与错误：
列表上不再谎报"已完成"，同时它自动落进 `_backfill_downloads` 的缺口，由全量决定后续。
**只作废、不删文件**——删用户的磁盘文件不是同步该做的事。

## 验收怎么跑的

真 Chromium（1560×1180，真实鼠标点击 + 真实键盘输入），在隔离实例上：

1. 先把验收库恢复成缺陷现场：`content_type='video'`、`download_status='done'`、
   `video_file=...m4a`、`subscription.only_new=true / sync_videos=false / auto_download=false`。
2. 真实点开卡片的同步开关 → 真实点开「下载范围」到全量 → 真实点「立即同步」。
3. 断言这条内容被改判、旧素材作废、`playable=false`，
   素材库「图文」筛选下能真实看到它。
4. 收尾按开跑前快照把开关恢复。

## 实测数字

| 检查 | 结果 |
|---|---|
| 开跑前确为「已完成的视频」（缺陷现场成立） | PASS |
| 全量同步 `status=success`、`updated=31`（这条真的被重新判过） | PASS |
| `content_type` 变 `image` | PASS |
| `download_status` 不再是 `done` | PASS |
| `playable=false` | PASS |
| 素材库「图文」筛选下能看到它 | PASS |

`console_errors=0 page_errors=0 api_5xx=0`，另有 `env_noise: demo_avatar_422 = 7`
（隔离库 demo 账号头像指向假域名 `demo.example.com`，头像代理按 SSRF 策略如实回 422，
属验收集自身数据噪音，已在脚本里单列，不混入缺陷判定）。

## 回归

- `tests/test_douyin_image_post.py` → **10 passed**（撤掉 `_is_image_post` 后 5 failed，
  证明测试抓得住而不只是陪跑）；
- `tests/test_sync_settings.py` → **17 passed**（新增 4 条：全量刷 `content_type`、
  `extra` 合并保住 `xsec_token`、作废假视频素材、反向改判不删文件）；
- 后端全量 `.venv/bin/python -m pytest tests/ -q -p no:randomly` → **1691 passed, 2 skipped**；
- `acceptance_download_scope_toggle.py`（`SYNC-03` 的验收）在本轮改动后重跑仍全 PASS。

## 范围边界（如实记录）

- 本次只验隔离实例。NAS 生产库里同类误判有多少条**没有统计、也没有主动回填**；
  下一条真实全量同步会自动纠正订阅名下的行（改判 + 作废）。
- 磁盘上那些已经下成音频的文件**不会自动删除**（只作废不删文件），要清理得单独确认。
