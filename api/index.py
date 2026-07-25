import os
import re
import json
import subprocess
import signal
import yt_dlp
from flask import Flask, render_template_string, request, jsonify, Response

app = Flask(__name__)
DOWNLOAD_FOLDER = '/storage/emulated/0/Download'

# Global State Management Engine
download_process = None
current_download_metadata = {}
progress_store = {"percent": "0%", "status": "idle"}

def sanitize_filename(name):
    name = name.encode('ascii', 'ignore').decode('ascii')
    name = re.sub(r'[^a-zA-Z0-9\s_]', '', name)
    name = name.replace(" ", "_")
    return name.strip()[:40] if name.strip() else "Social_Media_Download"

def format_size(bytes_size):
    if not bytes_size:
        return "Unknown"
    return f"{bytes_size / (1024 * 1024):.1f} MB"

# Mobile-Responsive Premium UI Template Matrix
HTML_TEMPLATE = """
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>StreamVault Pro - Ultimate Edition</title>
    <style>
        :root {
            --bg-color: #0b0813;
            --panel-bg: rgba(18, 14, 32, 0.7);
            --accent-primary: #00ffaa;
            --accent-secondary: #00bfff;
            --accent-warning: #ffaa00;
            --text-main: #f8f7fa;
            --text-muted: #8e8a9f;
        }

        body {
            font-family: -apple-system, BlinkMacSystemFont, "SF Pro Display", "Segoe UI", Roboto, sans-serif;
            background-color: var(--bg-color);
            background-image: 
                radial-gradient(at 0% 0%, rgba(0, 255, 170, 0.08) 0px, transparent 50%),
                radial-gradient(at 100% 100%, rgba(0, 191, 255, 0.08) 0px, transparent 50__);
            margin: 0; padding: 15px;
            display: flex; align-items: center; justify-content: center;
            min-height: 100vh; -webkit-font-smoothing: antialiased;
            box-sizing: border-box;
        }

        .gradient-border-box {
            position: relative; width: 100%; max-width: 450px;
            padding: 1px; border-radius: 24px;
            background: linear-gradient(135deg, rgba(255,255,255,0.1), rgba(255,255,255,0.03));
            overflow: hidden;
            box-shadow: 0 30px 60px rgba(0, 0, 0, 0.6);
            box-sizing: border-box;
        }

        .gradient-border-box::before {
            content: ''; position: absolute; top: -50%; left: -50%; width: 200%; height: 200%;
            background: conic-gradient(from 180deg at 50% 50%, transparent 0deg, var(--accent-primary) 120deg, var(--accent-secondary) 240deg, transparent 360deg);
            animation: rotateGlow 8s linear infinite; z-index: 0; opacity: 0.35;
        }

        .dashboard-container {
            position: relative; background: var(--panel-bg);
            backdrop-filter: blur(24px) saturate(180%); -webkit-backdrop-filter: blur(24px) saturate(180%);
            border-radius: 23px; padding: 35px 20px; z-index: 1; box-sizing: border-box; width: 100%;
        }

        .header-zone { text-align: center; margin-bottom: 30px; }
        
        .premium-tag {
            background: linear-gradient(90deg, rgba(0, 255, 170, 0.1), rgba(0, 191, 255, 0.1));
            color: #fff; font-size: 10px; font-weight: 700; text-transform: uppercase;
            letter-spacing: 2.5px; padding: 6px 16px; border-radius: 40px; display: inline-block;
            margin-bottom: 14px; border: 1px solid rgba(0, 255, 170, 0.25);
            box-shadow: 0 0 15px rgba(0, 255, 170, 0.1);
        }

        h1 {
            font-size: 26px; font-weight: 800; margin: 0 0 6px 0; letter-spacing: -0.8px;
            background: linear-gradient(135deg, #ffffff 30%, #a5a1b8 100%);
            -webkit-background-clip: text; -webkit-text-fill-color: transparent;
        }

        .subtitle { font-size: 13px; color: var(--text-muted); margin: 0; font-weight: 400; }
        
        .input-group { 
            display: flex; flex-direction: column; gap: 12px; margin-bottom: 25px; width: 100%; box-sizing: border-box;
        }
        
        .input-field {
            width: 100%; padding: 18px; background: rgba(8, 5, 15, 0.6);
            border: 1px solid rgba(255, 255, 255, 0.08); border-radius: 16px;
            color: #fff; font-size: 15px; transition: all 0.3s ease; box-sizing: border-box;
        }
        .input-field:focus {
            border-color: rgba(0, 255, 170, 0.5); outline: none;
            background: rgba(5, 3, 10, 0.85); box-shadow: 0 0 20px rgba(0, 255, 170, 0.1);
        }

        .btn {
            width: 100%; padding: 16px; background: var(--accent-primary); color: #040308;
            border: none; border-radius: 16px; font-size: 15px; font-weight: 700;
            cursor: pointer; transition: all 0.25s cubic-bezier(0.4, 0, 0.2, 1);
            box-shadow: 0 4px 15px rgba(0, 255, 170, 0.2); box-sizing: border-box;
        }
        .btn:hover:not(:disabled) { filter: brightness(1.1); transform: translateY(-1px); }
        .btn:disabled { background: #1c182a; color: #4b465d; box-shadow: none; cursor: not-allowed; }

        .control-row { display: flex; gap: 12px; margin-top: 15px; }
        .btn-pause { background: var(--accent-warning); color: #000; display: none; }
        .btn-resume { background: var(--accent-secondary); color: #000; display: none; }

        .preview-card {
            display: none; background: rgba(5, 3, 10, 0.4); border-radius: 20px;
            padding: 20px; border: 1px solid rgba(255, 255, 255, 0.04); margin-bottom: 25px;
            animation: slideUp 0.4s ease forwards; box-sizing: border-box; width: 100%;
        }
        .preview-video { width: 100%; border-radius: 14px; margin-bottom: 15px; background: #000; max-height: 260px; object-fit: contain; }
        .video-title { font-size: 15px; font-weight: 600; margin-bottom: 20px; color: #fff; line-height: 1.4; }
        
        .format-selector {
            width: 100%; padding: 16px; background: #120f22; border: 1px solid rgba(255, 255, 255, 0.08);
            border-radius: 12px; color: #fff; font-size: 14px; margin-bottom: 20px; outline: none; box-sizing: border-box;
        }

        .progress-wrapper {
            display: none; margin-top: 25px; background: rgba(5, 3, 10, 0.5);
            padding: 22px; border-radius: 18px; border: 1px solid rgba(255, 255, 255, 0.04);
            box-sizing: border-box; width: 100%;
        }
        .progress-text-track { display: flex; justify-content: space-between; font-size: 13px; margin-bottom: 10px; font-weight: 600; }
        .progress-bar-bg { width: 100%; height: 6px; background: #151126; border-radius: 10px; overflow: hidden; }
        .progress-bar-fill { width: 0%; height: 100%; background: linear-gradient(90deg, var(--accent-primary), var(--accent-secondary)); transition: width 0.2s cubic-bezier(0.1, 0.8, 0.3, 1); border-radius: 10px; }

        .status { padding: 18px; border-radius: 16px; font-size: 13px; text-align: center; display: none; margin-top: 20px; border: 1px solid transparent; width: 100%; box-sizing: border-box; }
        .status-working { background: rgba(255,255,255,0.02); border-color: rgba(255,255,255,0.05); color: var(--text-muted); align-items: center; justify-content: center; gap: 12px; }
        .status-success { background: rgba(0, 255, 170, 0.04); border-color: rgba(0, 255, 170, 0.15); color: #a3ffdc; }
        .status-error { background: rgba(255, 74, 74, 0.04); border-color: rgba(255, 74, 74, 0.15); color: #ffb3b3; }
        .spinner { width: 18px; height: 18px; border: 2px solid rgba(255, 255, 255, 0.1); border-top: 2px solid var(--accent-primary); border-radius: 50%; animation: spin 0.8s linear infinite; display: inline-block; }

        @keyframes rotateGlow { 0% { transform: rotate(0deg); } 100% { transform: rotate(360deg); } }
        @keyframes spin { 0% { transform: rotate(0deg); } 100% { transform: rotate(360deg); } }
        @keyframes slideUp { from { opacity: 0; transform: translateY(12px); } to { opacity: 1; transform: translateY(0); } }
    </style>
</head>
<body>

    <div class="gradient-border-box">
        <div class="dashboard-container">
            <div class="header-zone">
                <span class="badge premium-tag">ULTRA PLATINUM SE</span>
                <h1>StreamVault Pro</h1>
                <p class="subtitle">High-Fidelity Media Pipeline Engine</p>
            </div>
            
            <div class="input-group">
                <input type="text" id="videoUrl" class="input-field" placeholder="Paste link (TikTok, IG, YT...)" autocomplete="off">
                <button id="analyzeBtn" class="btn" onclick="analyzeLink()">Analyze Link</button>
            </div>

            <div id="previewCard" class="preview-card">
                <video id="videoPlayer" class="preview-video" controls playsinline muted></video>
                <div id="videoTitle" class="video-title"></div>
                
                <label style="font-size: 11px; color: var(--text-muted); display:block; margin-bottom:8px; font-weight:700; letter-spacing:0.5px;">SELECT OUTPUT SPECIFICATION:</label>
                <select id="formatDropdown" class="format-selector"></select>
                
                <button id="downloadBtn" class="btn" style="background: linear-gradient(90deg, var(--accent-primary), var(--accent-secondary)); font-weight:800;" onclick="triggerDownload()">Initialize Download</button>
                
                <div class="control-row">
                    <button id="pauseBtn" class="btn btn-pause" onclick="pauseDownload()">⏸ Pause</button>
                    <button id="resumeBtn" class="btn btn-resume" onclick="resumeDownload()">▶ Continue</button>
                </div>
            </div>

            <div id="progressWrapper" class="progress-wrapper">
                <div class="progress-text-track">
                    <span id="progressStatus">Downloading stream asset...</span>
                    <span id="progressPercent" style="color: var(--accent-primary);">0%</span>
                </div>
                <div class="progress-bar-bg">
                    <div id="progressBarFill" class="progress-bar-fill"></div>
                </div>
            </div>

            <div id="statusBox" class="status"></div>
        </div>
    </div>

    <script>
        let currentUrl = "";
        let eventSource = null;

        async function analyzeLink() {
            const url = document.getElementById('videoUrl').value.trim();
            if(!url) return;

            currentUrl = url;
            document.getElementById('previewCard').style.display = 'none';
            document.getElementById('progressWrapper').style.display = 'none';
            
            const statusBox = document.getElementById('statusBox');
            statusBox.style.display = 'flex';
            statusBox.className = 'status status-working';
            statusBox.innerHTML = '<div class="spinner"></div><span>Compiling remote streaming manifest nodes...</span>';
            document.getElementById('analyzeBtn').disabled = true;

            try {
                const response = await fetch('/analyze', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
                    body: `url=${encodeURIComponent(url)}`
                });
                const data = await response.json();

                if (data.status === 'success') {
                    statusBox.style.display = 'none';
                    document.getElementById('videoTitle').innerText = data.title;
                    
                    const player = document.getElementById('videoPlayer');
                    if(data.preview_url) {
                        player.src = data.preview_url;
                        player.style.display = 'block';
                    } else {
                        player.style.display = 'none';
                    }

                    const dropdown = document.getElementById('formatDropdown');
                    dropdown.innerHTML = '<option value="best">🎯 Highly Compressed Full HD (Max 1080p MP4)</option>';
                    data.formats.forEach(f => {
                        dropdown.innerHTML += `<option value="${f.id}">📺 ${f.height}p (${f.ext}) - [${f.size}] ${f.note}</option>`;
                    });
                    dropdown.innerHTML += '<option value="audio">🎵 Auditory Track Only (High-Quality MP3)</option>';

                    document.getElementById('previewCard').style.display = 'block';
                    document.getElementById('pauseBtn').style.display = 'none';
                    document.getElementById('resumeBtn').style.display = 'none';
                    document.getElementById('downloadBtn').style.display = 'block';
                } else {
                    statusBox.className = 'status status-error';
                    statusBox.innerHTML = `⚠️ <strong>Analysis Error:</strong> ${data.message}`;
                }
            } catch (err) {
                statusBox.className = 'status status-error';
                statusBox.innerHTML = '🛑 <strong>Pipeline Error:</strong> Communication frame failure.';
            } finally {
                document.getElementById('analyzeBtn').disabled = false;
            }
        }

        function startTelemetryStream() {
            if(eventSource) eventSource.close();
            
            eventSource = new EventSource('/progress-stream');
            eventSource.onmessage = function(event) {
                const data = JSON.parse(event.data);
                document.getElementById('progressBarFill').style.width = data.percent;
                document.getElementById('progressPercent').innerText = data.percent;
                document.getElementById('progressStatus').innerText = data.status;
            };
        }

        async function triggerDownload() {
            const format = document.getElementById('formatDropdown').value;
            document.getElementById('statusBox').style.display = 'none';
            document.getElementById('progressWrapper').style.display = 'block';
            
            document.getElementById('downloadBtn').style.display = 'none';
            document.getElementById('pauseBtn').style.display = 'block';
            document.getElementById('resumeBtn').style.display = 'none';

            startTelemetryStream();

            try {
                const response = await fetch('/download', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
                    body: `url=${encodeURIComponent(currentUrl)}&format_profile=${format}`
                });
                const data = await response.json();

                if (data.status === 'success') {
                    if(eventSource) eventSource.close();
                    document.getElementById('progressBarFill').style.width = '100%';
                    document.getElementById('progressPercent').innerText = '100%';
                    
                    const statusBox = document.getElementById('statusBox');
                    statusBox.style.display = 'block';
                    statusBox.className = 'status status-success';
                    statusBox.innerHTML = `✨ <strong>Render Complete!</strong> Saved safely as:<br><em style="font-size:12px;">${data.message}</em>`;
                    document.getElementById('previewCard').style.display = 'none';
                    document.getElementById('videoUrl').value = '';
                } else if (data.status === 'paused') {
                    // Handled gracefully via state toggle switches
                } else {
                    if(eventSource) eventSource.close();
                    const statusBox = document.getElementById('statusBox');
                    statusBox.style.display = 'block';
                    statusBox.className = 'status status-error';
                    statusBox.innerHTML = `⚠️ <strong>Execution Stop:</strong> ${data.message}`;
                }
            } catch (err) {
                if(eventSource) eventSource.close();
            }
        }

        async function pauseDownload() {
            document.getElementById('pauseBtn').style.display = 'none';
            document.getElementById('resumeBtn').style.display = 'block';
            document.getElementById('progressStatus').innerText = 'Pipeline Paused.';
            await fetch('/pause', { method: 'POST' });
        }

        async function resumeDownload() {
            document.getElementById('resumeBtn').style.display = 'none';
            document.getElementById('pauseBtn').style.display = 'block';
            startTelemetryStream();
            await fetch('/resume', { method: 'POST' });
            triggerDownload();
        }
    </script>
</body>
</html>
"""

@app.route('/')
def index():
    return render_template_string(HTML_TEMPLATE)

@app.route('/progress-stream')
def progress_stream():
    def generate():
        import time
        global progress_store
        while True:
            json_data = json.dumps({"percent": progress_store["percent"], "status": progress_store["status"]})
            yield f"data: {json_data}\n\n"
            time.sleep(0.2)
    return Response(generate(), mimetype='text/event-stream')

@app.route('/analyze', methods=['POST'])
def analyze():
    global progress_store
    progress_store = {"percent": "0%", "status": "Ready..."}
    url = request.form.get('url')
    if not url:
        return jsonify({'status': 'error', 'message': 'Target link configuration missing.'})

    base_meta_opts = {
        'quiet': True, 'no_warnings': True, 'nocheckcertificate': True,
        'http_headers': { 'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36' }
    }

    try:
        with yt_dlp.YoutubeDL(base_meta_opts) as ydl:
            info = ydl.extract_info(url, download=False)
        
        preview_url = None
        formats_list = info.get('formats', [])
        for f in reversed(formats_list):
            if f.get('vcodec') != 'none' and f.get('acodec') != 'none' and f.get('ext') == 'mp4':
                preview_url = f.get('url')
                break
        
        unique_formats = []
        seen_heights = set()
        for f in formats_list:
            if f.get('vcodec') != 'none' and f.get('height'):
                height = f['height']
                if height not in seen_heights:
                    seen_heights.add(height)
                    size_raw = f.get('filesize') or f.get('filesize_approx') or 0
                    unique_formats.append({
                        'id': f['format_id'], 'height': height, 'ext': f.get('ext', 'mp4'),
                        'size': format_size(size_raw), 'note': f.get('format_note', '') or f.get('resolution', '')
                    })

        unique_formats.sort(key=lambda x: x['height'], reverse=True)
        return jsonify({'status': 'success', 'title': info.get('title', 'Extracted Stream Asset'), 'preview_url': preview_url, 'formats': unique_formats})
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)})

@app.route('/download', methods=['POST'])
def download():
    global download_process, current_download_metadata, progress_store
    
    if request.form.get('url'):
        current_download_metadata['url'] = request.form.get('url')
        current_download_metadata['profile'] = request.form.get('format_profile', 'best')

    url = current_download_metadata.get('url')
    profile = current_download_metadata.get('profile', 'best')

    try:
        with yt_dlp.YoutubeDL({'quiet': True}) as ydl:
            info = ydl.extract_info(url, download=False)
        
        raw_title = info.get('title', 'Social Media Video')
        clean_title = sanitize_filename(raw_title)
        expected_ext = "mp4"

        # FIXED LOGIC: We pull natural tracks smoothly and enforce post-download re-muxing via FFmpeg
        format_flag = 'bestvideo[height<=1080]+bestaudio/best[height<=1080]/best'
        if profile == 'audio':
            format_flag = 'bestaudio/best'
            expected_ext = "mp3"
        elif profile != 'best':
            try:
                chosen_format = next(f for f in info['formats'] if f['format_id'] == profile)
                h = chosen_format['height']
                format_flag = f"bv[height={h}]+ba/best[height={h}]/best"
            except Exception:
                pass

        final_output_template = f"{DOWNLOAD_FOLDER}/{clean_title}.{expected_ext}"

        # Added explicit '--merge-output-format mp4' argument flags to guarantee clean file processing
        cmd = [
            'yt-dlp',
            url,
            '-f', format_flag,
            '-o', final_output_template,
            '--merge-output-format', 'mp4',
            '--hls-prefer-native',
            '--no-warnings',
            '--progress'
        ]
        
        if profile == 'audio':
            cmd.extend(['-x', '--audio-format', 'mp3', '--audio-quality', '192K'])

        download_process = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            preexec_fn=os.setsid
        )

        for line in iter(download_process.stdout.readline, ''):
            if '[download]' in line and '%' in line:
                match = re.search(r'(\d+\.\d+)%', line)
                if match:
                    pct = match.group(1) + "%"
                    size_match = re.search(r'of\s+([^\s]+)', line)
                    size_str = size_match.group(1) if size_match else ""
                    progress_store["percent"] = pct
                    progress_store["status"] = f"Streaming Data... ({pct} of {size_str})"
        
        download_process.wait()
        
        if download_process.returncode == 0:
            subprocess.run(['termux-media-scan', final_output_template], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            return jsonify({'status': 'success', 'message': f"{clean_title}.{expected_ext}"})
        else:
            if progress_store["status"] == "Pipeline Paused.":
                return jsonify({'status': 'paused'})
            return jsonify({'status': 'error', 'message': 'Download pipeline engine terminated or reset.'})

    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)})

@app.route('/pause', methods=['POST'])
def pause():
    global download_process, progress_store
    if download_process:
        try:
            progress_store["status"] = "Pipeline Paused."
            os.killpg(os.getpgid(download_process.pid), signal.SIGTERM)
        except Exception:
            pass
    return jsonify({'status': 'ok'})

@app.route('/resume', methods=['POST'])
def resume():
    global progress_store
    progress_store["status"] = "Resuming pipelines..."
    return jsonify({'status': 'ok'})

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000, debug=True)
