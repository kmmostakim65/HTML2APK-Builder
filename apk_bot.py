import base64
import io
import os
import re
import zipfile
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import requests
from telegram import Update
from telegram.ext import ApplicationBuilder, CommandHandler, ContextTypes, MessageHandler, filters

BOT_TOKEN = os.environ.get("8874781393:8874781393:AAE4M1FHRK0AFQLnNoC7NF3sQ-oRAVN46cE", "").strip()
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "").strip()
GITHUB_REPO = os.environ.get("GITHUB_REPO", "Kmmostafizur030-mms/apk-builder").strip()  # format: owner/repo
GITHUB_BRANCH = os.environ.get("GITHUB_BRANCH", "master").strip() 
WORKFLOW_FILE = "build-apk.yml"

ALLOWED_WEB_EXTS = {
    ".html", ".htm", ".css", ".js", ".mjs", ".json",
    ".svg", ".png", ".jpg", ".jpeg", ".webp", ".gif", ".ico",
    ".woff", ".woff2", ".ttf", ".txt", ".xml", ".webmanifest",
}
MAX_ZIP_BYTES = 20 * 1024 * 1024  # 20 MB


def gh_headers() -> Dict[str, str]:
    return {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
    }


def sanitize_slug(name: str, fallback: str = "web-app") -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "-", name.strip().lower()).strip("-")
    return cleaned[:35] or fallback


def sanitize_pkg_id(pkg: str) -> str:
    parts = [re.sub(r"[^a-z0-9]+", "", p.lower()) for p in pkg.strip().split(".") if p.strip()]
    valid_parts = [p for p in parts if p and not p[0].isdigit()]
    if len(valid_parts) < 2:
        return "com.kiron.webapp"
    return ".".join(valid_parts[:4])


def is_safe_member(member_name: str, extract_root: Path) -> bool:
    if not member_name or member_name.startswith("/") or member_name.startswith("\\"):
        return False
    resolved = (extract_root / member_name).resolve()
    root_resolved = extract_root.resolve()
    return resolved == root_resolved or str(resolved).startswith(str(root_resolved) + os.sep)


def normalize_zip_entries(entries: List[Tuple[str, bytes]]) -> List[Tuple[str, bytes]]:
    if not entries:
        return entries
    top_dirs = {p.split("/", 1)[0] for p, _ in entries if "/" in p}
    has_root = any("/" not in p for p, _ in entries)
    if not has_root and len(top_dirs) == 1:
        prefix = next(iter(top_dirs)) + "/"
        stripped = [(p[len(prefix):], b) for p, b in entries if p.startswith(prefix) and len(p) > len(prefix)]
        if stripped:
            return stripped
    return entries


def push_files_batch(files_map: Dict[str, bytes], commit_msg: str) -> Tuple[bool, str]:
    base_url = f"https://api.github.com/repos/{GITHUB_REPO}"
    headers = gh_headers()

    ref_res = requests.get(f"{base_url}/git/ref/heads/{GITHUB_BRANCH}", headers=headers, timeout=15)
    if ref_res.status_code != 200:
        return False, f"ব্রাঞ্চ '{GITHUB_BRANCH}' পাওয়া যায়নি ({ref_res.status_code})"

    latest_sha = ref_res.json()["object"]["sha"]
    commit_res = requests.get(f"{base_url}/git/commits/{latest_sha}", headers=headers, timeout=15)
    if commit_res.status_code != 200:
        return False, "সর্বশেষ কমিট আনা যায়নি"

    base_tree_sha = commit_res.json()["tree"]["sha"]
    tree_entries = []

    for repo_path, content_bytes in files_map.items():
        blob_res = requests.post(
            f"{base_url}/git/blobs",
            headers=headers,
            json={"content": base64.b64encode(content_bytes).decode("utf-8"), "encoding": "base64"},
            timeout=25,
        )
        if blob_res.status_code not in (200, 201):
            return False, f"Blob ব্যর্থ: {repo_path} ({blob_res.status_code})"
        tree_entries.append({
            "path": repo_path,
            "mode": "100644",
            "type": "blob",
            "sha": blob_res.json()["sha"],
        })

    tree_res = requests.post(
        f"{base_url}/git/trees",
        headers=headers,
        json={"base_tree": base_tree_sha, "tree": tree_entries},
        timeout=25,
    )
    if tree_res.status_code not in (200, 201):
        return False, f"Git Tree ব্যর্থ ({tree_res.status_code})"

    new_commit_res = requests.post(
        f"{base_url}/git/commits",
        headers=headers,
        json={"message": commit_msg, "tree": tree_res.json()["sha"], "parents": [latest_sha]},
        timeout=20,
    )
    if new_commit_res.status_code not in (200, 201):
        return False, f"Commit ব্যর্থ ({new_commit_res.status_code})"

    new_commit_sha = new_commit_res.json()["sha"]
    upd_res = requests.patch(
        f"{base_url}/git/refs/heads/{GITHUB_BRANCH}",
        headers=headers,
        json={"sha": new_commit_sha},
        timeout=20,
    )
    if upd_res.status_code != 200:
        return False, f"Ref আপডেট ব্যর্থ ({upd_res.status_code})"

    return True, new_commit_sha[:7]


def trigger_apk_workflow(build_folder: str, app_name: str, pkg_id: str) -> Tuple[bool, str]:
    url = f"https://api.github.com/repos/{GITHUB_REPO}/actions/workflows/{WORKFLOW_FILE}/dispatches"
    payload = {
        "ref": GITHUB_BRANCH,
        "inputs": {
            "build_folder": build_folder,
            "app_name": app_name[:40],
            "package_id": pkg_id,
        },
    }
    res = requests.post(url, headers=gh_headers(), json=payload, timeout=20)
    if res.status_code in (200, 201, 204):
        return True, "Workflow শুরু হয়েছে"
    return False, f"Workflow ট্রিগার ব্যর্থ ({res.status_code}): {res.text[:180]}"


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    app_name = context.user_data.get("app_name", "MyWebApp")
    pkg_id = context.user_data.get("pkg_id", "com.kiron.webapp")
    await update.message.reply_text(
        "🤖 *HTML/CSS/JS/ZIP → Android APK Builder Bot*\n\n"
        "• `.zip` অথবা `.html`, `.css`, `.js` ফাইল পাঠান\n"
        "• অ্যাপের নাম সেট করুন: `/appname আমার অ্যাপ`\n"
        "• Package ID সেট করুন: `/pkg com.example.myapp`\n\n"
        f"বর্তমান অ্যাপ নাম: `{app_name}`\n"
        f"বর্তমান Package ID: `{pkg_id}`",
        parse_mode="Markdown",
    )


async def set_appname(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args:
        await update.message.reply_text("ব্যবহার: `/appname Kiron Web App`", parse_mode="Markdown")
        return
    name = " ".join(context.args).strip()[:40]
    context.user_data["app_name"] = name
    await update.message.reply_text(f"✅ অ্যাপের নাম সেট হয়েছে: `{name}`", parse_mode="Markdown")


async def set_pkg(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args:
        await update.message.reply_text("ব্যবহার: `/pkg com.example.myapp`", parse_mode="Markdown")
        return
    pkg = sanitize_pkg_id(context.args[0])
    context.user_data["pkg_id"] = pkg
    await update.message.reply_text(f"✅ Package ID সেট হয়েছে: `{pkg}`", parse_mode="Markdown")


async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    doc = update.message.document
    if not doc:
        return

    user_id = update.effective_user.id
    app_name = context.user_data.get("app_name", "MyWebApp")
    pkg_id = context.user_data.get("pkg_id", "com.kiron.webapp")
    slug = sanitize_slug(app_name, "webapp")
    build_folder = f"builds/{user_id}/{slug}"

    filename = Path(doc.file_name or "upload").name
    ext = Path(filename).suffix.lower()

    if ext != ".zip" and ext not in ALLOWED_WEB_EXTS:
        await update.message.reply_text("❌ সমর্থিত নয়। `.zip`, `.html`, `.css`, `.js` বা ওয়েব অ্যাসেট ফাইল পাঠান।")
        return

    if ext == ".zip" and (doc.file_size or 0) > MAX_ZIP_BYTES:
        await update.message.reply_text("❌ ZIP ফাইলের সাইজ ২০ MB-এর বেশি হতে পারবে না।")
        return

    status_msg = await update.message.reply_text("⚙️ ফাইল প্রসেস করে APK বিল্ড শুরু করা হচ্ছে...")

    tg_file = await doc.get_file()
    raw_bytes = bytes(await tg_file.download_as_bytearray())

    rel_entries: List[Tuple[str, bytes]] = []
    if ext != ".zip":
        rel_entries.append((filename, raw_bytes))
    else:
        extract_root = Path("/tmp/apk_zip_extract")
        extract_root.mkdir(parents=True, exist_ok=True)
        raw_list: List[Tuple[str, bytes]] = []
        try:
            with zipfile.ZipFile(io.BytesIO(raw_bytes), "r") as zf:
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    if not is_safe_member(info.filename, extract_root):
                        continue
                    rel = Path(info.filename).as_posix().lstrip("./")
                    if rel.startswith("__MACOSX/") or Path(rel).name.startswith("._"):
                        continue
                    if Path(rel).suffix.lower() not in ALLOWED_WEB_EXTS:
                        continue
                    raw_list.append((rel, zf.read(info)))
        except zipfile.BadZipFile:
            await status_msg.edit_text("❌ সঠিক ZIP ফাইল নয়।")
            return
        rel_entries = normalize_zip_entries(raw_list)

    if not rel_entries:
        await status_msg.edit_text("❌ কোনো বৈধ ওয়েব ফাইল পাওয়া যায়নি।")
        return

    files_to_push: Dict[str, bytes] = {
        f"{build_folder}/{rel_path}": data for rel_path, data in rel_entries
    }
    ok, sha_or_err = push_files_batch(files_to_push, f"APK source {slug} for user {user_id}")
    if not ok:
        await status_msg.edit_text(f"❌ সোর্স পুশ ব্যর্থ:\n`{sha_or_err}`", parse_mode="Markdown")
        return

    wf_ok, wf_info = trigger_apk_workflow(build_folder, app_name, pkg_id)
    actions_url = f"https://github.com/{GITHUB_REPO}/actions"

    if not wf_ok:
        await status_msg.edit_text(f"⚠️ ফাইল পুশ হয়েছে (`{sha_or_err}`), কিন্তু {wf_info}")
        return

    await status_msg.edit_text(
        "🚀 *APK Build Workflow ট্রিগার হয়েছে!*\n\n"
        f"• অ্যাপ নাম: `{app_name}`\n"
        f"• Package ID: `{pkg_id}`\n"
        f"• ফাইল সংখ্যা: `{len(files_to_push)}`টি\n"
        f"• Commit: `{sha_or_err}`\n"
        f"• Actions স্ট্যাটাস: `{actions_url}`\n\n"
        "বিল্ড শেষ হলে GitHub Actions-এর **Artifacts** সেকশন থেকে `.apk` ফাইল ডাউনলোড করতে পারবেন।",
        parse_mode="Markdown",
    )


def main() -> None:
    if not BOT_TOKEN or not GITHUB_TOKEN or not GITHUB_REPO:
        raise RuntimeError("BOT_TOKEN, GITHUB_TOKEN এবং GITHUB_REPO সেট করুন।")

    app = ApplicationBuilder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("appname", set_appname))
    app.add_handler(CommandHandler("pkg", set_pkg))
    app.add_handler(MessageHandler(filters.Document.ALL, handle_document))
    app.run_polling()


if __name__ == "__main__":
    main()
