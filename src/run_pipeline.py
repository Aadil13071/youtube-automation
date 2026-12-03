import asyncio
import io
import json
import math
import os
import re
import subprocess
import tempfile
from pathlib import Path

import edge_tts
import requests
from PIL import Image, ImageDraw
from google.oauth2 import service_account
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

SHEET_TAB = "Content_Pipeline"
SCOPES_SA = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]
YOUTUBE_UPLOAD_SCOPE = ["https://www.googleapis.com/auth/youtube.upload"]
HTTP_HEADERS = {"User-Agent": "HinglishYouTubeAutomation/1.0 (educational-shorts)"}


def get_google_clients():
    sa_info = json.loads(os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"])
    sa_creds = service_account.Credentials.from_service_account_info(
        sa_info, scopes=SCOPES_SA
    )
    sheets = build("sheets", "v4", credentials=sa_creds)
    drive = build("drive", "v3", credentials=sa_creds)

    yt_creds = Credentials(
        token=None,
        refresh_token=os.environ["YT_REFRESH_TOKEN"],
        token_uri="https://oauth2.googleapis.com/token",
        client_id=os.environ["YT_CLIENT_ID"],
        client_secret=os.environ["YT_CLIENT_SECRET"],
        scopes=YOUTUBE_UPLOAD_SCOPE,
    )
    youtube = build("youtube", "v3", credentials=yt_creds)
    return sheets, drive, youtube


def fetch_next_queued_video(sheets, spreadsheet_id: str):
    resp = (
        sheets.spreadsheets()
        .values()
        .get(spreadsheetId=spreadsheet_id, range=f"{SHEET_TAB}!A1:R100")
        .execute()
    )
    rows = resp.get("values", [])
    if len(rows) < 2:
        return None

    headers = rows[0]
    for idx, row in enumerate(rows[1:], start=2):
        padded = row + [""] * (len(headers) - len(row))
        record = dict(zip(headers, padded))
        if record.get("Production_Stage", "").strip() == "Not Started":
            return idx, headers, record
    return None


def update_sheet_cells(sheets, spreadsheet_id: str, row_num: int, headers: list, updates: dict):
    data = []
    for col_name, value in updates.items():
        if col_name not in headers:
            continue
        col_idx = headers.index(col_name)
        col_letter = chr(ord("A") + col_idx)
        data.append({"range": f"{SHEET_TAB}!{col_letter}{row_num}", "values": [[value]]})
    if data:
        sheets.spreadsheets().values().batchUpdate(
            spreadsheetId=spreadsheet_id,
            body={"valueInputOption": "USER_ENTERED", "data": data},
        ).execute()


def fetch_script_doc_text(drive, scripts_folder_id: str, video_id: str, existing_link: str = "") -> str:
    doc_id = None
    url_match = re.search(r"/document/d/([a-zA-Z0-9_-]+)", existing_link or "")
    if url_match:
        doc_id = url_match.group(1)

    if not doc_id:
        safe_vid = video_id.replace("'", "\\'")
        query = (
            f"'{scripts_folder_id}' in parents "
            f"and mimeType = 'application/vnd.google-apps.document' "
            f"and name contains '{safe_vid}' "
            f"and trashed = false"
        )
        res = (
            drive.files()
            .list(q=query, orderBy="modifiedTime desc", pageSize=5, fields="files(id, name)")
            .execute()
        )
        files = res.get("files", [])
        if not files:
            raise FileNotFoundError(f"No Google Doc matching '{video_id}' found in 01_Scripts.")
        doc_id = files[0]["id"]

    raw_bytes = drive.files().export(fileId=doc_id, mimeType="text/plain").execute()
    text = raw_bytes.decode("utf-8") if isinstance(raw_bytes, bytes) else str(raw_bytes)
    return text.lstrip("\ufeff").strip()


def parse_script_doc(raw_text: str, fallback_title: str, fallback_topic: str) -> dict:
    title = fallback_title
    keywords = []
    tags = ["Shorts", "Hinglish"]
    desc_lines = []
    script_lines = []
    fallback_lines = []

    section = None
    has_explicit_script = False

    for line in raw_text.splitlines():
        stripped = line.strip()
        upper = stripped.upper()

        if upper.startswith("TITLE:"):
            val = stripped.split(":", 1)[1].strip()
            if val:
                title = val
            section = "TITLE"
        elif upper.startswith("KEYWORDS:"):
            val = stripped.split(":", 1)[1].strip()
            keywords = [k.strip() for k in val.split(",") if k.strip()]
            section = "KEYWORDS"
        elif upper.startswith("TAGS:"):
            val = stripped.split(":", 1)[1].strip()
            parsed_tags = [t.strip().lstrip("#") for t in val.split(",") if t.strip()]
            if parsed_tags:
                tags = parsed_tags
            section = "TAGS"
        elif upper.startswith("DESCRIPTION:"):
            val = stripped.split(":", 1)[1].strip()
            if val:
                desc_lines.append(val)
            section = "DESCRIPTION"
        elif upper.startswith("SCRIPT:"):
            has_explicit_script = True
            script_lines = []
            val = stripped.split(":", 1)[1].strip()
            if val:
                script_lines.append(val)
            section = "SCRIPT"
        else:
            if section == "DESCRIPTION":
                desc_lines.append(stripped)
            elif section == "SCRIPT":
                script_lines.append(stripped)
            elif section is None:
                fallback_lines.append(stripped)

    raw_narration = "\n".join(script_lines if has_explicit_script else fallback_lines).strip()
    clean_narration = re.sub(r"\[[^\]]+\]", "", raw_narration)
    clean_narration = re.sub(r"\s+", " ", clean_narration).strip()

    if not clean_narration:
        raise ValueError("Parsed script narration is empty.")

    if not keywords:
        clean_topic = fallback_topic.replace("_", " ").strip()
        keywords = ["technology abstract" if "test" in clean_topic.lower() else clean_topic]

    description = "\n".join(desc_lines).strip() or title
    hashtags = []
    for tag in tags:
        clean_tag = re.sub(r"[^A-Za-z0-9_]", "", tag)
        if clean_tag:
            ht = f"#{clean_tag}"
            if ht.lower() not in description.lower() and ht.lower() not in [h.lower() for h in hashtags]:
                hashtags.append(ht)
    if "#shorts" not in description.lower() and "#shorts" not in [h.lower() for h in hashtags]:
        hashtags.insert(0, "#Shorts")
    if hashtags:
        description = f"{description}\n\n{' '.join(hashtags)}"

    return {
        "title": title,
        "keywords": keywords,
        "tags": tags,
        "description": description,
        "narration": clean_narration,
    }


async def synthesize_hinglish_tts(text: str, voice: str, mp3_path: Path, srt_path: Path):
    communicate = edge_tts.Communicate(text=text, voice=voice, rate="+5%")
    submaker = edge_tts.SubMaker()
    with open(mp3_path, "wb") as audio_file:
        async for chunk in communicate.stream():
            if chunk["type"] == "audio":
                audio_file.write(chunk["data"])
            elif chunk["type"] in ("WordBoundary", "SentenceBoundary"):
                try:
                    submaker.feed(chunk)
                except Exception:
                    pass
    try:
        srt_content = submaker.get_srt()
        if srt_content.strip():
            srt_path.write_text(srt_content, encoding="utf-8")
    except Exception:
        pass


def save_vertical_image(img: Image.Image, out_path: Path, target_w: int = 1440, target_h: int = 2560):
    img = img.convert("RGB")
    src_w, src_h = img.size
    target_ratio = target_w / target_h
    src_ratio = src_w / src_h

    if src_ratio > target_ratio:
        new_w = int(src_h * target_ratio)
        left = (src_w - new_w) // 2
        img = img.crop((left, 0, left + new_w, src_h))
    else:
        new_h = int(src_w / target_ratio)
        top = (src_h - new_h) // 2
        img = img.crop((0, top, src_w, top + new_h))

    img = img.resize((target_w, target_h), Image.Resampling.LANCZOS)
    img.save(out_path, "JPEG", quality=92)


def make_gradient_fallback(out_path: Path, idx: int):
    palettes = [
        ((15, 23, 42), (30, 58, 138)),
        ((24, 24, 27), (88, 28, 135)),
        ((17, 24, 39), (15, 118, 110)),
        ((30, 27, 75), (157, 23, 77)),
    ]
    c1, c2 = palettes[idx % len(palettes)]
    w, h = 1440, 2560
    img = Image.new("RGB", (w, h))
    draw = ImageDraw.Draw(img)
    for y in range(h):
        ratio = y / h
        r = int(c1[0] + (c2[0] - c1[0]) * ratio)
        g = int(c1[1] + (c2[1] - c1[1]) * ratio)
        b = int(c1[2] + (c2[2] - c1[2]) * ratio)
        draw.line([(0, y), (w, y)], fill=(r, g, b))
    img.save(out_path, "JPEG", quality=90)


def download_openverse_images(queries: list[str], work_dir: Path, total_images: int = 4) -> list[Path]:
    image_paths = []
    seen_urls = set()

    for query in queries:
        if len(image_paths) >= total_images:
            break
        try:
            resp = requests.get(
                "https://api.openverse.org/v1/images/",
                headers=HTTP_HEADERS,
                params={"q": query, "license_type": "commercial", "page_size": 8},
                timeout=25,
            )
            if resp.status_code != 200:
                continue
            results = resp.json().get("results", [])
        except Exception:
            results = []

        for item in results:
            if len(image_paths) >= total_images:
                break
            url = item.get("url")
            if not url or url in seen_urls:
                continue
            try:
                img_resp = requests.get(url, headers=HTTP_HEADERS, timeout=20)
                if img_resp.status_code != 200:
                    continue
                img = Image.open(io.BytesIO(img_resp.content))
                if min(img.size) < 400:
                    continue
                out_path = work_dir / f"img_{len(image_paths)}.jpg"
                save_vertical_image(img, out_path)
                seen_urls.add(url)
                image_paths.append(out_path)
                break
            except Exception:
                continue

    while len(image_paths) < total_images:
        out_path = work_dir / f"img_{len(image_paths)}.jpg"
        make_gradient_fallback(out_path, len(image_paths))
        image_paths.append(out_path)

    return image_paths


def get_media_duration(file_path: Path) -> float:
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(file_path),
    ]
    return float(subprocess.check_output(cmd, text=True).strip())


def render_vertical_short(images: list[Path], audio_path: Path, srt_path: Path, output_mp4: Path, work_dir: Path):
    audio_dur = get_media_duration(audio_path)
    clip_dur = (audio_dur + 0.5) / len(images)
    frames = max(30, math.ceil(clip_dur * 30))

    clips = []
    for idx, img_path in enumerate(images):
        clip_path = work_dir / f"clip_{idx}.mp4"
        zoom_expr = (
            "min(zoom+0.0007,1.15)" if idx % 2 == 0 else "if(eq(on,1),1.15,max(1.0,zoom-0.0007))"
        )
        subprocess.run(
            [
                "ffmpeg", "-y", "-i", str(img_path),
                "-vf",
                f"zoompan=z='{zoom_expr}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={frames}:s=1080x1920:fps=30,format=yuv420p",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                "-an", str(clip_path),
            ],
            check=True,
        )
        clips.append(clip_path)

    concat_list = work_dir / "concat.txt"
    concat_list.write_text("\n".join(f"file '{c.as_posix()}'" for c in clips), encoding="utf-8")
    stitched_video = work_dir / "stitched.mp4"
    subprocess.run(
        [
            "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_list),
            "-t", f"{audio_dur + 0.3:.2f}", "-c", "copy", str(stitched_video),
        ],
        check=True,
    )

    vf_filter = "null"
    if srt_path.exists() and srt_path.stat().st_size > 0:
        escaped_srt = srt_path.as_posix().replace(":", r"\:")
        vf_filter = (
            f"subtitles='{escaped_srt}':force_style="
            "'FontName=DejaVu Sans,FontSize=14,PrimaryColour=&H00FFFFFF,"
            "OutlineColour=&H00000000,BorderStyle=1,Outline=2,Alignment=2,MarginV=120'"
        )

    subprocess.run(
        [
            "ffmpeg", "-y",
            "-i", str(stitched_video),
            "-i", str(audio_path),
            "-vf", vf_filter,
            "-c:v", "libx264", "-preset", "medium", "-crf", "21",
            "-c:a", "aac", "-b:a", "192k",
            "-shortest", str(output_mp4),
        ],
        check=True,
    )


def upload_to_drive(drive, file_path: Path, folder_id: str) -> str:
    metadata = {"name": file_path.name, "parents": [folder_id]}
    media = MediaFileUpload(str(file_path), mimetype="video/mp4", resumable=True)
    created = drive.files().create(body=metadata, media_body=media, fields="webViewLink").execute()
    return created.get("webViewLink", "")


def upload_to_youtube(
    youtube, file_path: Path, title: str, description: str, tags: list[str], privacy: str
) -> str:
    privacy_status = privacy.lower() if privacy.lower() in ("private", "unlisted", "public") else "private"
    body = {
        "snippet": {
            "title": title[:100],
            "description": description,
            "tags": tags[:15],
            "categoryId": "22",
        },
        "status": {
            "privacyStatus": privacy_status,
            "selfDeclaredMadeForKids": False,
        },
    }
    media = MediaFileUpload(str(file_path), mimetype="video/mp4", chunksize=-1, resumable=True)
    request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)
    response = None
    while response is None:
        _, response = request.next_chunk()
    return f"https://youtube.com/shorts/{response['id']}"


def main():
    spreadsheet_id = os.environ["SPREADSHEET_ID"]
    scripts_folder_id = os.environ["DRIVE_SCRIPTS_FOLDER_ID"]
    exports_folder_id = os.environ["DRIVE_EXPORTS_FOLDER_ID"]
    voice = os.getenv("TTS_VOICE", "hi-IN-MadhurNeural")

    sheets, drive, youtube = get_google_clients()
    queued = fetch_next_queued_video(sheets, spreadsheet_id)
    if not queued:
        print("No rows with Production_Stage == 'Not Started'. Exiting cleanly.")
        return

    row_num, headers, record = queued
    video_id = record["Video_ID"].strip()
    fallback_title = record.get("Working_Title") or f"{video_id} Hinglish Short"
    fallback_topic = record.get("Topic_Normalized") or "science facts"
    privacy = record.get("Publication_Status") or "Private"

    update_sheet_cells(sheets, spreadsheet_id, row_num, headers, {"Production_Stage": "Rendering"})

    try:
        raw_doc = fetch_script_doc_text(
            drive, scripts_folder_id, video_id, existing_link=record.get("Drive_Asset_Link", "")
        )
        parsed = parse_script_doc(raw_doc, fallback_title, fallback_topic)

        with tempfile.TemporaryDirectory() as tmp:
            work_dir = Path(tmp)
            audio_path = work_dir / f"{video_id}.mp3"
            srt_path = work_dir / f"{video_id}.srt"
            output_mp4 = work_dir / f"{video_id}.mp4"

            asyncio.run(synthesize_hinglish_tts(parsed["narration"], voice, audio_path, srt_path))
            images = download_openverse_images(parsed["keywords"], work_dir, total_images=4)
            render_vertical_short(images, audio_path, srt_path, output_mp4, work_dir)

            drive_url = upload_to_drive(drive, output_mp4, exports_folder_id)
            yt_title = (
                parsed["title"]
                if "#shorts" in parsed["title"].lower()
                else f"{parsed['title']} #Shorts"
            )
            yt_url = upload_to_youtube(
                youtube,
                output_mp4,
                title=yt_title,
                description=parsed["description"],
                tags=parsed["tags"],
                privacy=privacy,
            )

        update_sheet_cells(
            sheets,
            spreadsheet_id,
            row_num,
            headers,
            {
                "Script_Status": "Approved",
                "Production_Stage": "Uploaded",
                "Drive_Asset_Link": drive_url,
                "YouTube_URL": yt_url,
                "Error_Log": "None",
            },
        )
        print(f"Completed {video_id}: {yt_url}")

    except Exception as exc:
        update_sheet_cells(
            sheets,
            spreadsheet_id,
            row_num,
            headers,
            {"Production_Stage": "Error", "Error_Log": str(exc)[:300]},
        )
        raise


if __name__ == "__main__":
    main()
