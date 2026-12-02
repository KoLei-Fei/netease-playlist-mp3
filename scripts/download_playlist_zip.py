from __future__ import annotations

import argparse
import base64
import ctypes
import ctypes.wintypes as wt
import hashlib
import json
import os
import pathlib
import re
import shutil
import sqlite3
import sys
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any
from urllib.parse import parse_qs, urlparse

import requests
from Crypto.Cipher import AES

SKILL_VERSION = "1.0.0"
DEFAULT_OUTPUT_BASE = pathlib.Path.cwd() / "网易云歌单MP3"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


class SkillError(RuntimeError):
    pass


class DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wt.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


CryptUnprotectData = ctypes.windll.crypt32.CryptUnprotectData
CryptUnprotectData.argtypes = [
    ctypes.POINTER(DATA_BLOB),
    ctypes.POINTER(wt.LPWSTR),
    ctypes.POINTER(DATA_BLOB),
    ctypes.c_void_p,
    ctypes.c_void_p,
    wt.DWORD,
    ctypes.POINTER(DATA_BLOB),
]
CryptUnprotectData.restype = wt.BOOL


def _blob(data: bytes) -> tuple[DATA_BLOB, Any]:
    buf = ctypes.create_string_buffer(data)
    return DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf


def dpapi_decrypt(data: bytes) -> bytes:
    in_blob, keepalive = _blob(data)
    out_blob = DATA_BLOB()
    if not CryptUnprotectData(
        ctypes.byref(in_blob), None, None, None, None, 0, ctypes.byref(out_blob)
    ):
        raise ctypes.WinError()
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out_blob.pbData)


def find_cookie_profile() -> tuple[pathlib.Path, pathlib.Path]:
    base = pathlib.Path(os.environ["LOCALAPPDATA"]) / "Netease" / "CloudMusic"
    candidates = []
    for folder in base.glob("webapp*"):
        prefs = folder / "LocalPrefs.json"
        cookies = folder / "Cookies"
        if prefs.is_file() and cookies.is_file():
            candidates.append((max(prefs.stat().st_mtime, cookies.stat().st_mtime), prefs, cookies))
    if not candidates:
        raise SkillError(
            "未找到网易云音乐客户端登录数据。请先启动并登录网易云音乐客户端，再重试。"
        )
    _, prefs, cookies = max(candidates, key=lambda item: item[0])
    return prefs, cookies


def load_login_cookies() -> list[tuple[str, str]]:
    prefs_path, cookie_path = find_cookie_profile()
    prefs = json.loads(prefs_path.read_text(encoding="utf-8"))
    encrypted_key = base64.b64decode(prefs["os_crypt"]["encrypted_key"])
    if encrypted_key[:5] != b"DPAPI":
        raise SkillError("无法识别本机网易云音乐 Cookie 加密格式。")
    key = dpapi_decrypt(encrypted_key[5:])

    temp_dir = pathlib.Path(os.environ.get("TEMP", ".")) / "netease-playlist-mp3"
    temp_dir.mkdir(parents=True, exist_ok=True)
    temp_db = temp_dir / f"cookies-{os.getpid()}-{time.time_ns()}.sqlite"
    shutil.copy2(cookie_path, temp_db)
    try:
        con = sqlite3.connect(temp_db)
        try:
            rows = con.execute(
                "select host_key,name,path,encrypted_value from cookies"
            ).fetchall()
        finally:
            con.close()
    finally:
        temp_db.unlink(missing_ok=True)

    wanted = {
        "MUSIC_U",
        "__csrf",
        "NMTID",
        "WEVNSM",
        "WNMCID",
        "deviceId",
        "appver",
        "channel",
        "os",
        "osver",
    }
    decoded: dict[str, tuple[str, str]] = {}
    for host, name, path, encrypted in rows:
        if name not in wanted:
            continue
        try:
            if encrypted[:3] in (b"v10", b"v11"):
                cipher = AES.new(key, AES.MODE_GCM, nonce=encrypted[3:15])
                value = cipher.decrypt_and_verify(
                    encrypted[15:-16], encrypted[-16:]
                ).decode("utf-8")
            elif encrypted:
                value = dpapi_decrypt(encrypted).decode("utf-8")
            else:
                continue
        except Exception:
            continue
        if name == "MUSIC_U" and path != "/":
            continue
        decoded[name] = (host, value)

    if "MUSIC_U" not in decoded:
        raise SkillError(
            "未读取到网易云音乐登录凭证。请先在网易云音乐客户端登录，再重试。"
        )
    return [(name, value) for name, (_host, value) in decoded.items()]


def build_session(cookies: list[tuple[str, str]]) -> requests.Session:
    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT, "Referer": "https://music.163.com/"})
    for name, value in cookies:
        session.cookies.set(name, value, domain=".music.163.com", path="/")
    return session


def validate_login(session: requests.Session) -> None:
    response = session.get("https://music.163.com/api/nuser/account/get", timeout=30)
    response.raise_for_status()
    payload = response.json()
    if payload.get("code") != 200 or not payload.get("account"):
        raise SkillError("网易云音乐登录已失效，请重新登录客户端后重试。")


def extract_inputs(values: list[str]) -> list[str]:
    normalized = " ".join(values).replace("\\:", ":").replace("\\/", "/")
    found = re.findall(r"(?:https?://|music\.163\.com/)[^\s<>\"'）)，。]+", normalized)
    cleaned = [item.rstrip(".,;)]}，。；、") for item in found]
    if cleaned:
        return list(dict.fromkeys(cleaned))
    bare_ids = re.findall(r"\b\d{8,12}\b", normalized)
    return list(dict.fromkeys(bare_ids))


def resolve_playlist_id(session: requests.Session, raw: str) -> str:
    if raw.isdigit():
        return raw
    url = raw if raw.startswith(("http://", "https://")) else f"https://{raw}"
    response = session.get(url, timeout=30, allow_redirects=True)
    response.raise_for_status()
    final_url = response.url
    parsed = urlparse(final_url)
    playlist_id = parse_qs(parsed.query).get("id", [""])[0]
    if not playlist_id:
        match = re.search(r"playlist\?id=(\d+)", final_url + " " + response.text)
        if match:
            playlist_id = match.group(1)
    if not playlist_id or not playlist_id.isdigit():
        raise SkillError(f"无法从链接解析歌单 ID: {raw}")
    return playlist_id


@dataclass
class Track:
    playlist: str
    index: int
    song_id: str
    title: str
    artist: str


@dataclass
class Result:
    playlist: str
    index: int
    original_song_id: str
    actual_song_id: str
    title: str
    artist: str
    status: str
    filename: str = ""
    size: int = 0
    message: str = ""


def fetch_playlist(session: requests.Session, playlist_id: str) -> tuple[str, list[Track]]:
    endpoint = "https://music.163.com/api/v6/playlist/detail"
    response = session.get(endpoint, params={"id": playlist_id, "n": 100000, "s": 0}, timeout=30)
    response.raise_for_status()
    payload = response.json()
    if payload.get("code") != 200:
        raise SkillError(f"歌单 {playlist_id} 获取失败: {payload.get('message') or payload.get('code')}")
    playlist = payload.get("playlist") or {}
    name = playlist.get("name") or f"网易云歌单_{playlist_id}"
    track_ids = [str(item["id"]) for item in (playlist.get("trackIds") or [])]
    expected = int(playlist.get("trackCount") or 0)
    if not track_ids:
        raise SkillError(f"歌单 {name} 没有可解析曲目。")
    if expected and len(track_ids) != expected:
        raise SkillError(f"歌单 {name} 曲目数不完整: {len(track_ids)}/{expected}")
    first_page = {str(song.get("id")): song for song in (playlist.get("tracks") or [])}
    tracks = []
    for index, song_id in enumerate(track_ids, start=1):
        song = first_page.get(song_id) or {}
        tracks.append(Track(name, index, song_id, song.get("name") or "", ""))
    fill_details(session, tracks)
    return name, tracks


def fill_details(session: requests.Session, tracks: list[Track]) -> None:
    endpoint = "https://music.163.com/api/song/detail"
    ids = [track.song_id for track in tracks]
    details: dict[str, dict[str, Any]] = {}
    for offset in range(0, len(ids), 50):
        batch = ids[offset : offset + 50]
        response = session.get(
            endpoint,
            params={"ids": json.dumps(batch, separators=(",", ":"))},
            timeout=30,
        )
        response.raise_for_status()
        payload = response.json()
        for song in payload.get("songs") or []:
            details[str(song.get("id"))] = song
    for track in tracks:
        song = details.get(track.song_id) or {}
        track.title = song.get("name") or track.title or f"未命名歌曲_{track.song_id}"
        artists = song.get("ar") or song.get("artists") or []
        track.artist = ", ".join(
            artist.get("name", "").strip()
            for artist in artists
            if artist.get("name")
        ) or "未知歌手"


def sanitize_filename(value: str, max_length: int = 220) -> str:
    value = re.sub(r'[\\/:*?"<>|\r\n\t]', "_", value)
    value = re.sub(r"_+", "_", value).strip(" ._")
    return (value or "未命名")[:max_length]


def safe_file_name(track: Track) -> str:
    return f"{track.index:02d} - {sanitize_filename(f'{track.artist} - {track.title}')}.mp3"


def request_audio_info(session: requests.Session, song_id: str) -> dict[str, Any]:
    endpoint = "https://music.163.com/api/song/enhance/player/url"
    errors: list[str] = []
    for bitrate in (320000, 192000, 128000):
        response = session.get(
            endpoint,
            params={"id": song_id, "ids": json.dumps([int(song_id)]), "br": bitrate},
            timeout=30,
        )
        if response.status_code != 200:
            errors.append(f"{bitrate}:HTTP {response.status_code}")
            continue
        payload = response.json()
        data = payload.get("data") or []
        if not data:
            errors.append(f"{bitrate}:无数据")
            continue
        info = data[0]
        if info.get("code") != 200 or not info.get("url"):
            reason = info.get("message") or info.get("code") or "无地址"
            errors.append(f"{bitrate}:{reason}")
            continue
        media_type = str(info.get("type") or "").lower()
        if media_type and media_type != "mp3":
            errors.append(f"{bitrate}:非 MP3({media_type})")
            continue
        return info
    raise SkillError("; ".join(errors[-3:]))


def normalized_text(value: str) -> str:
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", value.casefold())


def normalize_song_title(value: str) -> str:
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", value.casefold())


def find_alternate_version(
    session: requests.Session, track: Track
) -> tuple[dict[str, Any], str] | None:
    query = f"{track.title} {track.artist}".strip()
    response = session.get(
        "https://music.163.com/api/search/get/web",
        params={"csrf_token": "", "type": 1, "s": query, "limit": 40, "offset": 0},
        timeout=30,
    )
    if response.status_code != 200:
        return None
    songs = (response.json().get("result") or {}).get("songs") or []
    title_key = normalize_song_title(track.title)
    artist_key = normalized_text(track.artist)
    for song in songs:
        candidate_id = str(song.get("id") or "")
        if not candidate_id or candidate_id == track.song_id:
            continue
        if normalize_song_title(song.get("name") or "") != title_key:
            continue
        candidate_artists = ", ".join(
            artist.get("name", "") for artist in (song.get("artists") or [])
        )
        if artist_key and artist_key not in normalized_text(candidate_artists):
            continue
        try:
            return request_audio_info(session, candidate_id), candidate_id
        except Exception:
            continue
    return None


def mp3_header_valid(path: pathlib.Path) -> bool:
    try:
        with path.open("rb") as handle:
            head = handle.read(4)
        return head[:3] == b"ID3" or (
            len(head) >= 2 and (head[0] & 0xFF) == 0xFF and (head[1] & 0xE0) == 0xE0
        )
    except OSError:
        return False


def download_stream(
    session: requests.Session,
    info: dict[str, Any],
    destination: pathlib.Path,
) -> None:
    temp = destination.with_name(f"{destination.name}.{time.time_ns()}.part")
    try:
        with session.get(info["url"], stream=True, timeout=60) as response:
            response.raise_for_status()
            digest = hashlib.md5()
            size = 0
            with temp.open("wb") as handle:
                for chunk in response.iter_content(1024 * 1024):
                    if not chunk:
                        continue
                    handle.write(chunk)
                    digest.update(chunk)
                    size += len(chunk)
        expected_md5 = str(info.get("md5") or "").lower()
        if expected_md5 and digest.hexdigest().lower() != expected_md5:
            raise SkillError("下载文件 MD5 校验失败")
        expected_size = info.get("size")
        if expected_size and int(expected_size) != size:
            raise SkillError(f"下载文件大小校验失败: {size}/{expected_size}")
        if not mp3_header_valid(temp):
            raise SkillError("下载文件不是有效的 MP3")
        os.replace(temp, destination)
    finally:
        temp.unlink(missing_ok=True)


def download_track(
    cookies: list[tuple[str, str]],
    track: Track,
    playlist_dir: pathlib.Path,
    force: bool,
) -> Result:
    filename = safe_file_name(track)
    destination = playlist_dir / filename
    if not force and destination.is_file() and mp3_header_valid(destination):
        return Result(
            track.playlist,
            track.index,
            track.song_id,
            track.song_id,
            track.title,
            track.artist,
            "ok",
            filename,
            destination.stat().st_size,
            "复用已有文件",
        )

    last_error = ""
    for attempt in range(2):
        session = build_session(cookies)
        try:
            try:
                info = request_audio_info(session, track.song_id)
                actual_id = track.song_id
                message = ""
            except Exception as original_error:
                last_error = str(original_error)
                alternate = find_alternate_version(session, track)
                if not alternate:
                    raise SkillError(f"原曲不可下载，且未找到可用的同曲目版本: {original_error}")
                info, actual_id = alternate
                message = f"原曲不可下载，使用同曲目版本 ID={actual_id}"
            download_stream(session, info, destination)
            return Result(
                track.playlist,
                track.index,
                track.song_id,
                actual_id,
                track.title,
                track.artist,
                "ok",
                filename,
                destination.stat().st_size,
                message,
            )
        except Exception as exc:
            last_error = str(exc)
            if attempt == 0:
                time.sleep(1)
    return Result(
        track.playlist,
        track.index,
        track.song_id,
        track.song_id,
        track.title,
        track.artist,
        "failed",
        "",
        0,
        last_error,
    )


def make_zip(
    zip_path: pathlib.Path,
    playlist_dir: pathlib.Path,
    playlist_name: str,
    results: list[Result],
) -> None:
    successful = [result for result in results if result.status == "ok" and result.filename]
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as archive:
        for result in successful:
            source = playlist_dir / result.filename
            archive.write(source, arcname=f"{playlist_name}/{result.filename}")


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(
        description="将网易云音乐歌单下载为经过校验的 MP3 ZIP 压缩包"
    )
    parser.add_argument("inputs", nargs="*", help="歌单链接、分享文案或歌单 ID")
    parser.add_argument("--output-dir", type=pathlib.Path, help="本次运行的输出目录")
    parser.add_argument("--workers", type=int, default=4, help="并行下载数，默认 4")
    parser.add_argument("--force", action="store_true", help="覆盖已有 MP3")
    parser.add_argument("--dry-run", action="store_true", help="只解析歌单，不下载")
    parser.add_argument(
        "--limit-tracks", type=int, default=0, help=argparse.SUPPRESS
    )
    args = parser.parse_args()

    if not args.inputs:
        parser.error("至少提供一个歌单链接、分享文案或歌单 ID")
    extracted = extract_inputs(args.inputs)
    if not extracted:
        parser.error("未在输入中找到网易云歌单链接或歌单 ID")

    cookies = load_login_cookies()
    session = build_session(cookies)
    validate_login(session)

    playlist_ids = []
    for raw in extracted:
        playlist_id = resolve_playlist_id(session, raw)
        if playlist_id not in playlist_ids:
            playlist_ids.append(playlist_id)

    playlists = []
    for playlist_id in playlist_ids:
        name, tracks = fetch_playlist(session, playlist_id)
        playlists.append((playlist_id, name, tracks))
        print(f"PLAYLIST={name}")
        print(f"PLAYLIST_ID={playlist_id}")
        print(f"TRACK_COUNT={len(tracks)}")

    if args.dry_run:
        return 0

    run_id = datetime.now().strftime("%Y%m%d_%H%M%S")
    if args.output_dir:
        output_root = args.output_dir.resolve()
    else:
        base = pathlib.Path(os.environ.get("NETEASE_MP3_OUTPUT_DIR", DEFAULT_OUTPUT_BASE))
        output_root = (base / run_id).resolve()
    output_root.mkdir(parents=True, exist_ok=True)

    summary = {
        "generated_at": datetime.now().astimezone().isoformat(),
        "skill_version": SKILL_VERSION,
        "total": 0,
        "success": 0,
        "failed": 0,
        "zip_paths": [],
        "playlists": [],
    }
    used_names: set[str] = set()
    for playlist_id, playlist_name, all_tracks in playlists:
        base_name = sanitize_filename(playlist_name, max_length=120)
        directory_name = base_name
        if directory_name in used_names:
            directory_name = f"{base_name}_{playlist_id}"
        used_names.add(directory_name)
        playlist_dir = output_root / directory_name
        playlist_dir.mkdir(parents=True, exist_ok=True)
        tracks = all_tracks[: args.limit_tracks] if args.limit_tracks else all_tracks
        print(f"\n开始下载 {playlist_name}: {len(tracks)} 首", flush=True)

        results: list[Result] = []
        with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
            futures = {
                pool.submit(download_track, cookies, track, playlist_dir, args.force): track
                for track in tracks
            }
            for done, future in enumerate(as_completed(futures), start=1):
                result = future.result()
                results.append(result)
                state = "完成" if result.status == "ok" else "失败"
                extra = f"；{result.message}" if result.message else ""
                print(
                    f"[{done:02d}/{len(tracks):02d}] {state} #{result.index:02d} "
                    f"{result.artist} - {result.title}{extra}",
                    flush=True,
                )
        results.sort(key=lambda item: item.index)
        ok_count = sum(item.status == "ok" for item in results)
        failed = len(results) - ok_count
        zip_path = output_root / f"{directory_name}.zip"
        make_zip(zip_path, playlist_dir, directory_name, results)

        report = {
            "playlist_id": playlist_id,
            "playlist_name": playlist_name,
            "total": len(results),
            "success": ok_count,
            "failed": failed,
            "zip_path": str(zip_path),
            "zip_size": zip_path.stat().st_size,
            "tracks": [asdict(item) for item in results],
        }
        report_path = output_root / f"{directory_name}.json"
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

        print(f"ZIP_PATH={zip_path}")
        print(f"ZIP_SIZE={zip_path.stat().st_size}")
        print(f"SUCCESS={ok_count}")
        print(f"FAILED={failed}")
        for item in results:
            if item.status != "ok":
                print(
                    f"TRACK_FAILED=#{item.index:02d} {item.artist} - {item.title}: {item.message}"
                )
        summary["total"] += len(results)
        summary["success"] += ok_count
        summary["failed"] += failed
        summary["zip_paths"].append(str(zip_path))
        summary["playlists"].append(report)

    summary_path = output_root / "summary.json"
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nSUMMARY_PATH={summary_path}")
    print(f"TOTAL={summary['total']} SUCCESS={summary['success']} FAILED={summary['failed']}")
    return 0 if summary["failed"] == 0 else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SkillError as exc:
        print(f"ERROR={exc}", file=sys.stderr, flush=True)
        sys.exit(2)
    except requests.RequestException as exc:
        print(f"ERROR=网络请求失败: {exc}", file=sys.stderr, flush=True)
        sys.exit(2)
    except Exception as exc:
        print(f"ERROR={exc}", file=sys.stderr, flush=True)
        sys.exit(2)
