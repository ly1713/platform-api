# 凭证解不开时报错是一句空话 · 修复验收证据

对应总账条目 `OBS-26`（`docs/known-issues.md`）。

## 缺陷是什么

`app/core/crypto.py::decrypt_credential` 直接把 `cryptography` 抛的 `InvalidTag` 往外扔。
`InvalidTag` 的 **`str()` 是空字符串**，于是调用方拼出来的错误长这样：

```python
# app/services/sync_service.py:113
return _finish(db, run, "error", error=f"拉取失败: {exc}")
#                                            ↑ 空
```

同步记录里只剩 `拉取失败: `，后面什么都没有。眼睛看到的是一句被截断的话，
库里的 `sync_run.error` 也就这么存着——**能复现、能看见，但拿不到任何可行动的信息**。

这不是理论上才会发生：`SYNC-03` 的隔离实例验收里就真踩到了。`PLATFORM_DATA_DIR`
指到新目录时程序会**新生成**一把 `secret.key`，而库里的凭证是用旧密钥加密的，
于是每一次同步都失败成一句空话，排查花了大半天。

## 修了什么

`decrypt_credential` 捕获 `InvalidTag`，换成一句**能直接行动**的话，并且
**只报事实**（现在用的是哪把密钥）而不乱猜原因：

```
凭证解密失败：当前密钥和加密这条凭证时用的不是同一把
（现用 /tmp/xsai-wrongkey-data/secret.key（指纹 6d3e24f7））。
通常是数据目录被换过、或 secret.key 被重新生成。
把原来的密钥文件放回去（或设 PLATFORM_CREDENTIAL_ENC_KEY 指向它）再重试；
原密钥确实丢了就只能重新登录/重填一次凭证。
```

配套：

- 新增 `CredentialDecryptError(RuntimeError)`，上层既能照常当普通异常处理，
  又能精确区分「是凭证问题、不是网络问题」；
- 新增 `key_source_label()`，报告密钥来源（env / keyfile / 数据目录默认位置）
  并附 8 位 sha256 指纹——**指纹不可反推**，可以给用户看，用来判断「两边的密钥
  是不是同一把」。密钥本身绝不出现在错误里；
- base64 坏、密文短于 nonce、解密成功但不是 JSON，三种情况各有各的话。

## 验收怎么跑的

不是单测冒充验收。起了一个**独立 API 实例**（`127.0.0.1:9322`）跑同一份代码，
只把 `PLATFORM_DATA_DIR` 指向一把**随机生成的错误密钥**，然后走真实同步路径：

```
$ PLATFORM_DATA_DIR=/tmp/xsai-wrongkey-data … python -m app.workers.runner   # 不需要
$ curl -X POST http://127.0.0.1:9322/api/subscriptions/10/sync -H "Authorization: Bearer …"
```

真正的解密发生在 `sync_service.py:107`，实测落库结果：

| | 修复前 | 修复后 |
|---|---|---|
| `sync_run.error` | `拉取失败: ` | `拉取失败: 凭证解密失败：当前密钥和加密这条凭证时用的不是同一把（现用 /tmp/xsai-wrongkey-data/secret.key（指纹 6d3e24f7））。通常是数据目录被换过、或 secret.key 被重新生成。把原来的密钥文件放回去（或设 PLATFORM_CREDENTIAL_ENC_KEY 指向它）再重试；原密钥确实丢了就只能重新登录/重填一次凭证。` |

`sync_run` id = 35（库 `platform_accept`），`status='error'`。

## 回归

`tests/test_crypto.py` → **10 passed**（新增 4 条）：

- `test_wrong_key_raises_readable_error_instead_of_empty_message`——错误非空、
  含「不是同一把」「secret.key」「PLATFORM_CREDENTIAL_ENC_KEY」，且**不含密钥本身**；
- `test_sync_error_text_is_not_blank_when_credential_cannot_be_decrypted`——站在
  `sync_service` 的拼串位置断言最终文本不会是 `拉取失败: `；
- `test_malformed_ciphertext_reports_what_is_wrong`——base64 坏 / 太短各有各的话；
- `test_key_source_label_names_the_file_and_a_reversible_safe_fingerprint`——指纹可对照、不可反推。

全量 `tests/` → **1710 passed, 2 skipped**。

## 范围边界

- 只改了「解不开的时候说什么」。密钥的管理策略（轮换、多把并行）没有动，
  也不在本条范围内。
- 指纹是 sha256 前 8 位，用于人工比对，不是安全边界。
