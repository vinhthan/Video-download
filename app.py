"""Web tải video: Flask + yt-dlp."""
import ipaddress, os, shutil, socket, tempfile, threading, time, uuid
from urllib.parse import unquote, urlparse
from flask import Flask, jsonify, request, send_file
import yt_dlp

app = Flask(__name__)
PASSWORD = os.environ.get("APP_PASSWORD", "")   # đặt khi đưa lên mạng
JOBS = {}
SLOTS = threading.Semaphore(2)                  # tối đa 2 video tải cùng lúc
TTL = 30 * 60                                   # giữ file 30 phút

def check(data):
    if PASSWORD and unquote(request.headers.get("X-Password", "")) != PASSWORD:
        raise ValueError("Sai mật khẩu")
    url = (data.get("url") or "").strip()
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise ValueError("Link không hợp lệ")
    try:  # chặn link trỏ vào mạng nội bộ của server
        ips = {i[4][0] for i in socket.getaddrinfo(p.hostname, None)}
    except OSError:
        raise ValueError("Không tìm thấy trang web này")
    if not all(ipaddress.ip_address(ip).is_global for ip in ips):
        raise ValueError("Link không được phép")
    return url

def cleanup():
    for k, j in list(JOBS.items()):
        if j["status"] in ("done", "error") and time.time() - j["time"] > TTL:
            shutil.rmtree(j["dir"], ignore_errors=True)
            JOBS.pop(k, None)

@app.errorhandler(ValueError)
def bad(e):
    return jsonify(error=str(e)), 400

@app.errorhandler(yt_dlp.utils.DownloadError)
def ytdl_error(e):
    return jsonify(error="Không đọc được video: " + str(e)[:300]), 400

@app.get("/")
def home():
    return send_file("index.html")

@app.post("/api/info")
def info():
    url = check(request.get_json(silent=True) or {})
    with yt_dlp.YoutubeDL({"quiet": True, "noplaylist": True}) as y:
        d = y.extract_info(url, download=False)
    heights = sorted({f["height"] for f in d.get("formats", [])
                      if f.get("height") and f.get("vcodec") != "none"}, reverse=True)
    return jsonify(title=d.get("title"), thumbnail=d.get("thumbnail"),
                   duration=d.get("duration"), heights=heights)

def run(job_id, url, quality):
    job = JOBS[job_id]
    def hook(d):
        total = d.get("total_bytes") or d.get("total_bytes_estimate")
        if d["status"] == "downloading" and total:
            job.update(status="downloading", percent=int(d["downloaded_bytes"] * 100 / total))
        elif d["status"] == "finished":
            job.update(status="processing")
    opts = {"quiet": True, "noplaylist": True, "progress_hooks": [hook],
            "outtmpl": os.path.join(job["dir"], "%(title).80B.%(ext)s"),
            "max_filesize": 2 * 1024**3}
    if quality == "mp3":
        opts.update(format="ba/b", postprocessors=[
            {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"}])
    else:
        h = f"[height<={int(quality)}]" if quality.isdigit() else ""
        opts.update(format=f"bv*{h}+ba/b{h}", merge_output_format="mp4/mkv",
                    format_sort=["res", "vcodec:h264", "acodec:aac"])
    with SLOTS:
        try:
            with yt_dlp.YoutubeDL(opts) as y:
                y.download([url])
            files = [f for f in os.listdir(job["dir"]) if not f.endswith(".part")]
            if not files:
                raise RuntimeError("Không tạo được file (có thể vượt quá 2 GB)")
            path = max((os.path.join(job["dir"], f) for f in files), key=os.path.getsize)
            job.update(status="done", percent=100, file=path, time=time.time())
        except Exception as e:
            job.update(status="error", error=str(e)[:300], time=time.time())

@app.post("/api/download")
def download():
    data = request.get_json(silent=True) or {}
    url, quality = check(data), str(data.get("quality", "best"))
    if quality not in ("best", "mp3") and not quality.isdigit():
        raise ValueError("Chất lượng không hợp lệ")
    cleanup()
    job_id = uuid.uuid4().hex
    JOBS[job_id] = {"status": "queued", "percent": 0, "dir": tempfile.mkdtemp(), "time": time.time()}
    threading.Thread(target=run, args=(job_id, url, quality), daemon=True).start()
    return jsonify(id=job_id)

@app.get("/api/status/<job_id>")
def status(job_id):
    j = JOBS.get(job_id)
    if not j:
        return jsonify(error="Phiên tải đã hết hạn, hãy tải lại"), 404
    return jsonify(status=j["status"], percent=j["percent"], error=j.get("error"))

@app.get("/api/file/<job_id>")
def file(job_id):
    j = JOBS.get(job_id)
    if not j or j["status"] != "done":
        return "File không còn", 404
    return send_file(j["file"], as_attachment=True)

if __name__ == "__main__":
    app.run(port=int(os.environ.get("PORT", 8000)))
