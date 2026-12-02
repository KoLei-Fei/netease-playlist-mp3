---
name: netease-playlist-mp3
description: 在 Windows 上将用户提供的网易云音乐歌单或分享链接完整下载为经过校验的 MP3 ZIP，并返回本地文件路径；依赖已登录的网易云音乐客户端，不用于其他音乐平台或仅需在线播放的场景。
---

# 网易云歌单下载

## 目标

接收一个或多个网易云音乐歌单分享链接，直接输出每张歌单对应的 MP3 ZIP 绝对路径。客户端登录有效时，不需要用户手动选择歌曲，也不要先下载 `.ncm` 再转换；脚本按网易云返回的最高可用 MP3 码率下载，并自动校验文件。

## 执行

1. 所有确定性工作交给 [scripts/download_playlist_zip.py](scripts/download_playlist_zip.py)，不要在每次任务中重写下载逻辑。
2. 将用户提供的整段分享文案作为一个参数传入，脚本会自行提取链接并处理 `https\://` 形式：

```powershell
$skillRoot = Join-Path $env:USERPROFILE ".codex\skills\netease-playlist-mp3"
python "$skillRoot\scripts\download_playlist_zip.py" "分享歌单: 歌单名 https://163cn.tv/xxxx (@网易云音乐)"
```

3. 多个歌单可以继续追加参数，每张歌单会生成独立 ZIP。
4. 用户指定输出位置时追加 `--output-dir "目标目录"`。未指定时使用当前工作目录下的 `网易云歌单MP3\<运行时间>`，也可用环境变量 `NETEASE_MP3_OUTPUT_DIR` 修改根目录。
5. 脚本 stdout 中的 `ZIP_PATH=`、`SUCCESS=`、`FAILED=`、`TRACK_FAILED=` 和 `SUMMARY_PATH=` 是最终结果依据。不要猜测或编造路径。

## 登录与依赖

- 脚本读取本机网易云音乐客户端当前登录状态，不会输出或上传 Cookie。
- 出现“未找到网易云音乐客户端登录数据”或“登录已失效”时，请用户打开并登录网易云音乐客户端，然后原命令重试；不要向用户索取 Cookie。
- 若提示缺少 Python 包，执行：

```powershell
python -m pip install requests pycryptodome
```

## 结果处理

- 正常完成时，回复每张歌单的 ZIP 绝对路径、歌曲数和 ZIP 大小。
- 某首原曲接口不可用时，脚本会自动搜索同标题、同歌手的可下载版本，并在 JSON 中记录替代版本 ID。
- 仍有关键曲目失败时，脚本仍会生成可用的部分 ZIP。此时必须明确写“部分完成”，列出 `TRACK_FAILED`，不要把部分 ZIP 描述为完整歌单。
- 交付前确认每个 `ZIP_PATH` 文件存在；脚本已对 MP3 的大小、MD5、文件头和 ZIP CRC 做校验。
- 最终回复使用简体中文，优先给结论和可点击的绝对路径，不逐首罗列全部歌曲。

## 红线

- 不使用其他音乐平台或第三方音源替代整个歌单。
- 不将两个歌单合并成一个 ZIP，除非用户明确要求合并。
- 不把未验证的文件或未完成的下载标记为成功。
