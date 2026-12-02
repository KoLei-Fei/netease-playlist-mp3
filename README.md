# 网易云歌单转 MP3 Skill

一个用于 Codex 的个人 skill：把网易云音乐歌单或分享链接批量下载为经过校验的 MP3，并按每张歌单生成 ZIP。

## 功能

- 解析 `163cn.tv` 短链接、完整歌单链接、歌单 ID 和包含链接的分享文案。
- 自动读取本机已登录网易云音乐客户端的登录状态，不需要手动复制 Cookie。
- 获取完整 `trackIds`，不会只下载歌单页面前若干首。
- 优先下载最高可用的 320 kbps MP3，无法获取时再尝试较低 MP3 码率。
- 原曲不可下载时，搜索同标题、同歌手的可下载版本。
- 校验下载文件的大小、MD5、MP3 文件头和 ZIP CRC。
- 每张歌单生成独立 ZIP，并输出绝对文件路径。

## 环境要求

- Windows
- 网易云音乐桌面客户端，并保持登录
- Python 3
- 依赖：

```powershell
python -m pip install -r scripts/requirements.txt
```

## 安装为 Codex Skill

将本目录放到：

```text
%USERPROFILE%\.codex\skills\netease-playlist-mp3
```

然后在 Codex 中使用：

```text
使用 $netease-playlist-mp3 下载这个歌单：
分享歌单: ... https://163cn.tv/xxxx (@网易云音乐)
```

## 直接运行

```powershell
python .\scripts\download_playlist_zip.py `
  "分享歌单: 歌单名 https://163cn.tv/xxxx (@网易云音乐)"
```

指定输出目录：

```powershell
python .\scripts\download_playlist_zip.py `
  --output-dir "D:\Music\网易云歌单" `
  "https://music.163.com/playlist?id=2552435810"
```

多个歌单可继续追加参数，每个歌单会生成独立 ZIP。

默认输出位置：

```text
.\网易云歌单MP3\<运行时间>\<歌单名>.zip
```

也可通过环境变量修改默认根目录：

```powershell
$env:NETEASE_MP3_OUTPUT_DIR = "D:\Music\网易云歌单MP3"
```

## 输出状态

脚本会打印以下字段：

```text
ZIP_PATH=...
ZIP_SIZE=...
SUCCESS=...
FAILED=...
TRACK_FAILED=...
SUMMARY_PATH=...
```

如果部分歌曲仍不可用，ZIP 会保留成功下载的曲目并返回非零退出码；请根据 `TRACK_FAILED` 和 JSON 报告确认缺项。

## 隐私与使用

- 脚本只在本机读取网易云客户端的 Cookie 数据库，不打印、不上传 Cookie。
- Cookie 数据库会临时复制到系统临时目录，读取后立即删除。
- 请仅下载你有权访问和使用的音乐，并遵守网易云音乐的服务条款及当地法律。
