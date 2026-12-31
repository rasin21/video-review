#!/usr/bin/env python3
"""영상 검수 도구: 영상을 보며 남긴 메모를 Claude Code로 전달합니다. (파이썬 기본 기능만 사용)
  check 영상            자동 점검: 검은 화면, 멈춘 화면, 무음, 음량
  frames 영상 [초 ...]   원하는 시각의 화면을 이미지 한 장으로 모아 보기 (시각 생략: 전체에서 고르게 12장)
  serve [영상]          검수 화면 열기 (영상 생략: 이 폴더의 마지막 검수를 이어서) [--no-open]
  suggest 초 의견 [--end 초]   Claude 의견을 화면에 미리 표시
  wait [--timeout 초]   새 메모나 최종 승인이 올 때까지 기다렸다가 출력
  pending               끝나지 않은 메모와 의견 응답 출력
  version 영상          수정본 등록 (done보다 먼저 실행)
  done 번호 --reply 설명 [--at 초]   처리 완료 표시 (--at: 수정본에서 확인할 시각)
  ask 번호 --reply 질문  사용자에게 되묻기
  rules [--last 개수]   내 편집 기준과 지난 메모 기록 보기
  stop                  검수 화면 닫기
"""
import argparse, base64, copy, http.client, json, math, mimetypes, os, re, secrets, shutil, socket, subprocess, sys
import tempfile, threading, time, unicodedata, urllib.error, urllib.request, webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
BASE = Path.cwd() / ".video-review"
CURRENT = BASE / "current.json"
LOCK = threading.RLock()
# 편집 기준과 기록은 작업 폴더가 바뀌어도 이어지도록 홈 폴더에 둔다
HOME = Path(os.environ.get("VIDEO_REVIEW_HOME") or Path.home() / ".video-review")
RULES, HISTORY, LAST = HOME / "편집기준.md", HOME / "기록.jsonl", HOME / "최근폴더.txt"
OPEN = ("draft", "queued", "working", "question")


def fmt(t):
    d = round(t * 10)
    return f"{d // 600}:{d // 10 % 60:02}.{d % 10}"


def save_json(path, data):
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    for n in range(10):
        try:
            return os.replace(tmp, path)
        except PermissionError:  # 윈도우 백신·동기화 프로그램이 잠깐 잡고 있는 경우
            if n == 9:
                raise
            time.sleep(.1)


def load_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def remember(video, it, result):
    row = dict(date=time.strftime("%Y-%m-%d"), video=video, time=it["start"], memo=it["text"], result=result)
    try:  # 기록은 부가 기능이라 실패해도 검수를 막지 않는다
        HOME.mkdir(parents=True, exist_ok=True)
        with HISTORY.open("a", encoding="utf-8") as h:
            h.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass


def same(a, b):
    try:
        return os.path.samefile(a, b)
    except OSError:
        return unicodedata.normalize("NFC", str(a)) == unicodedata.normalize("NFC", str(b))


def stamp(path):
    s = path.stat()
    return [s.st_size, int(s.st_mtime)]


def left(state):
    return sum(i["status"] in OPEN for i in state["items"])


class Review:
    def __init__(self, folder):
        self.dir, self.s = folder, load_json(folder / "state.json")
        self.last_poll, self.last_cli = 0, time.time()
        self.requests, self.proxying, self.children = 0, {}, []

    @classmethod
    def create(cls, video):
        n = 1
        while (BASE / f"{video.stem}-{n}").exists():
            n += 1
        folder = BASE / f"{video.stem}-{n}"
        folder.mkdir(parents=True)
        save_json(folder / "state.json", dict(next=1, videos=[], items=[]))
        r = cls(folder)
        r.add_video(video)
        r.save()
        return r

    def save(self):
        save_json(self.dir / "state.json", self.s)

    def add_video(self, path):
        if any(same(v["path"], path) for v in self.s["videos"]):
            raise ValueError("이미 등록된 파일입니다. 수정본은 새 파일 이름으로 저장하세요.")
        v = dict(v=len(self.s["videos"]) + 1, path=str(path), name=path.name, stamp=stamp(path))
        self.s["videos"].append(v)
        self.s.update(open=v["v"], approved=None)
        return v

    def item(self, i):
        for x in self.s["items"]:
            if x["id"] == int(i):
                return x
        raise ValueError(f"{i}번 메모가 없습니다.")

    def ancestors(self, it):
        """이어 쓴 메모의 앞 대화를 처음부터 차례로"""
        out = []
        while it.get("parent"):
            it = self.item(it["parent"])
            out.insert(0, it)
        return out

    def name(self, n):
        return next(v["name"] for v in self.s["videos"] if v["v"] == n)

    def public(self):
        now = time.time()
        return dict(videos=[dict(v=v["v"], name=v["name"], proxy=self.proxy_file(v) is not None) for v in self.s["videos"]],
                    items=self.s["items"], approved=self.s.get("approved"), open=self.s.get("open"),
                    connected=now - self.last_poll < 5, quiet=now - self.last_cli)

    def post(self, path, d):
        """상태를 바꾸는 모든 요청. 저장까지 성공해야 반영되고, 실패하면 되돌린다."""
        before = copy.deepcopy(self.s)
        try:
            r = self.apply(path, d)
            if self.s != before:
                self.save()
            return r
        except Exception:
            self.s = before
            raise

    def apply(self, path, d):
        S = self.s
        # 기다리기만 하는 wait는 "작업 중"의 소식으로 치지 않는다
        if path in ("/api/update", "/api/version") or path == "/api/pull" and d.get("all"):
            self.last_cli = time.time()
        if path == "/api/items":
            return self.new_item(d)
        if path == "/api/edit":
            it = self.item(d["id"])
            if it["status"] == "suggest":
                it["status"] = "draft" if d.get("accept") else "closed"
                it["answer"] = "고쳐 달라고 함" if d.get("accept") else "괜찮다고 함"
                if d.get("accept"):
                    S["approved"] = None
                else:
                    remember(self.name(it["v"]), it, "Claude 의견을 사용자가 괜찮다고 함")
            elif d.get("delete") and it["status"] in ("draft", "queued", "working"):
                S["items"].remove(it)
                if it["parent"]:  # 이어 쓴 메모를 지우면 원래 메모를 되살린다
                    self.item(it["parent"])["status"] = it["parent_was"]
            elif d.get("requeue") and it["status"] == "working":
                it.update(status="queued", again=True)
            elif it["status"] not in ("draft", "queued"):
                raise ValueError("이미 Claude가 가져간 메모입니다. 취소를 누르고 새 메모로 남겨 주세요.")
            elif not str(d.get("text", "")).strip():
                raise ValueError("메모 내용이 비어 있습니다.")
            else:
                it["text"] = str(d["text"]).strip()
                if d.get("send"):
                    it["status"] = "queued"
        elif path == "/api/send":
            for it in S["items"]:
                if it["status"] == "draft":
                    it["status"] = "queued"
        elif path == "/api/pull":
            info = dict(dir=str(self.dir), videos=S["videos"], working=[i["id"] for i in S["items"] if i["status"] == "working"])
            if d.get("peek"):
                return info
            every = d.get("all")
            if not every:
                self.last_poll = time.time()
            got = [dict(i) for i in S["items"] if i["status"] == "queued" or every and i["status"] == "working"]
            for i in got:
                self.item(i["id"])["status"] = "working"
                self.last_cli = time.time()
            ap = S.get("approved")
            fresh = ap["v"] if ap and (every or not ap["told"]) else None
            if fresh:
                ap["told"] = True
            return dict(info, items=got, approved=fresh, drafts=sum(i["status"] == "draft" for i in S["items"]),
                        opinions=[i for i in S["items"] if i.get("by")] if every or fresh else [],
                        questions=[i for i in S["items"] if i["status"] == "question"] if every else [],
                        parents={str(i["id"]): self.ancestors(i) for i in got})
        elif path == "/api/update":
            it = self.item(d["id"])
            again = it["status"] == "queued" and it.get("again")
            if not again and it["status"] not in (("working", "question") if d["status"] == "done" else ("working",)):
                raise ValueError(f"{it['id']}번은 Claude가 처리 중인 메모가 아닙니다. pending으로 번호를 확인하세요.")
            if d.get("at") is not None and not (math.isfinite(d["at"]) and d["at"] >= 0):
                raise ValueError("--at 값이 올바르지 않습니다.")
            it.update(status=d["status"], reply=d["reply"], result_v=S["videos"][-1]["v"], at=d.get("at"))
            if d["status"] == "done":
                remember(self.name(it["v"]), it, d["reply"])
        elif path == "/api/approve":
            if any(i["status"] in ("draft", "queued", "working") for i in S["items"]):
                raise ValueError("아직 처리하지 않은 메모가 있습니다. 보내거나 지운 뒤 완료해 주세요.")
            if not any(v["v"] == d["v"] for v in S["videos"]):
                raise ValueError("없는 버전입니다.")
            S["approved"] = dict(v=d["v"], told=False)
        elif path == "/api/version":
            return self.add_video(Path(d["path"]))
        elif path == "/api/open":
            S["open"] = int(d["v"])
        elif path == "/api/proxy":
            return self.proxy(int(d["v"]))
        else:
            raise ValueError("알 수 없는 요청")
        return dict(ok=True)

    def new_item(self, d):
        S = self.s
        old = next((i for i in S["items"] if d.get("key") and i.get("key") == d["key"]), None)
        if old:  # 응답이 끊겨 다시 보낸 같은 메모: 새로 만들지 않고 고친 글만 반영
            if old["status"] in ("draft", "queued") and str(d["text"]).strip():
                old.update(text=str(d["text"]).strip(), status="queued" if d.get("send") else old["status"])
            return dict(ok=True, id=old["id"])

        def num(k):
            if d.get(k) is None:
                return None
            n = float(d[k])
            if not math.isfinite(n) or n < 0:
                raise ValueError("시각이나 위치 값이 올바르지 않습니다.")
            return n
        it = dict(id=S["next"], v=int(d["v"]), start=num("start"), end=num("end"), x=num("x"), y=num("y"), w=num("w"), h=num("h"),
                  shot_at=num("shot_at"), text=str(d["text"]).strip(), parent=d.get("parent"), key=d.get("key"),
                  status="queued" if d.get("send") else "draft")
        if not it["text"]:
            raise ValueError("메모 내용이 비어 있습니다.")
        if not any(v["v"] == it["v"] for v in S["videos"]) or it["start"] is None:
            raise ValueError("영상 정보가 올바르지 않습니다.")
        if d.get("suggest"):
            it.update(status="suggest", by="claude")
        else:
            S["approved"] = None
        if it["parent"]:
            p = self.item(it["parent"])
            if p["status"] == "closed":
                raise ValueError("이미 이어서 남긴 메모가 있습니다. 화면을 눌러 새 메모로 남겨 주세요.")
            it["parent_was"], p["status"] = p["status"], "closed"
        if str(d.get("image", "")).startswith("data:image/png;base64,"):
            f = self.dir / f"메모-{it['id']}.png"
            f.write_bytes(base64.b64decode(d["image"].split(",", 1)[1]))
            it["image"] = str(f)
        S["next"] += 1
        S["items"].append(it)
        return dict(ok=True, id=it["id"])

    def proxy_file(self, v):
        f = self.dir / f"보기용-v{v['v']}.mp4"
        return f if f.is_file() else None

    def proxy(self, n):
        v = next(x for x in self.s["videos"] if x["v"] == n)
        if self.proxy_file(v):
            return dict(state="ready")
        if n in self.proxying:
            return dict(state=self.proxying[n])
        if not shutil.which("ffmpeg"):
            return dict(state="브라우저가 재생하지 못하는 형식입니다. ffmpeg를 설치하면 자동 변환됩니다.")
        self.proxying[n] = "working"
        out = self.dir / f"보기용-v{n}.mp4"
        tmp = self.dir / f"변환중-v{n}-{os.getpid()}.mp4"
        p = subprocess.Popen(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", v["path"], "-map", "0:v:0", "-map", "0:a:0?", "-vf",
                              "scale=-2:'min(720,trunc(ih/2)*2)',format=yuv420p", "-c:v", "libx264", "-preset", "veryfast", "-crf", "24",
                              "-c:a", "aac", "-movflags", "+faststart", str(tmp)],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.children.append(p)

        def work():
            try:
                if p.wait() == 0:
                    os.replace(tmp, out)  # 다 만들어진 파일만 보기용이 된다
                    self.proxying.pop(n, None)
                    return
            except OSError:
                pass
            self.proxying[n] = "변환에 실패했습니다. 파일이 손상되지 않았는지 확인하세요."
            if tmp.exists():
                tmp.unlink()
        threading.Thread(target=work, daemon=True).start()
        return dict(state="working")


def handler(R, token):
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a): pass

        def send(self, code, body, ctype="application/json"):
            b = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
            self.send_response(code)
            for k, v in (("Content-Type", ctype + "; charset=utf-8"), ("Content-Length", str(len(b))), ("Cache-Control", "no-store"),
                         ("X-Frame-Options", "DENY"), ("Content-Security-Policy", "frame-ancestors 'none'"),
                         ("X-Content-Type-Options", "nosniff"), ("Referrer-Policy", "no-referrer")):
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(b)

        def allowed(self, tok):
            # 다른 웹사이트가 이 도구를 통해 Claude에게 지시를 보내지 못하게 막는다
            R.requests += 1
            port = self.server.server_address[1]
            host = self.headers.get("Host") in (f"127.0.0.1:{port}", f"localhost:{port}")
            if host and (tok is None or secrets.compare_digest(tok.encode(), token.encode())):
                return True
            self.close_connection = True
            self.send(403, dict(error="접근할 수 없습니다."))
            return False

        def do_GET(self):
            path, _, q = self.path.partition("?")
            if path == "/":
                if self.allowed(None):
                    page = (HERE / "index.html").read_text(encoding="utf-8").replace("__TOKEN__", token)
                    self.send(200, page.encode(), "text/html")
                return
            if not self.allowed(self.headers.get("X-Token") or q):
                return
            if path == "/api/state":
                with LOCK:
                    b = json.dumps(R.public(), ensure_ascii=False).encode()
                return self.send(200, b)
            m = re.fullmatch(r"/media/(\d+)(p?)", path)
            v = m and next((x for x in R.s["videos"] if x["v"] == int(m[1])), None)
            f = (R.proxy_file(v) if m[2] else Path(v["path"])) if v else None
            if not f or not f.is_file():
                return self.send(404, dict(error="파일이 없습니다."))
            self.media(f)

        def media(self, f):
            size = f.stat().st_size
            a, b, code = 0, size - 1, 200
            r = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
            if r and (r[1] or r[2]):
                code = 206
                a = int(r[1]) if r[1] else max(0, size - int(r[2]))
                b = min(int(r[2]), size - 1) if r[1] and r[2] else size - 1
                if a > b:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    return self.end_headers()
            self.send_response(code)
            self.send_header("Content-Type", mimetypes.guess_type(f.name)[0] or "video/mp4")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(b - a + 1))
            if code == 206:
                self.send_header("Content-Range", f"bytes {a}-{b}/{size}")
            self.end_headers()
            try:
                with f.open("rb") as h:
                    h.seek(a)
                    rest = b - a + 1
                    while rest > 0:
                        c = h.read(min(1 << 18, rest))
                        if not c:
                            self.close_connection = True
                            break
                        self.wfile.write(c)
                        rest -= len(c)
            except OSError:
                self.close_connection = True

        def do_POST(self):
            if not self.allowed(self.headers.get("X-Token", "")):
                return
            try:
                n = int(self.headers.get("Content-Length", 0))
                if n > 40_000_000:
                    self.close_connection = True
                    raise ValueError("메모가 너무 큽니다.")
                d = json.loads(self.rfile.read(n) or b"{}")
                if self.path == "/api/stop":
                    self.send(200, dict(ok=True))
                    threading.Thread(target=self.server.shutdown).start()
                    return
                with LOCK:
                    b = json.dumps(R.post(self.path, d), ensure_ascii=False).encode()
                self.send(200, b)
            except (ValueError, KeyError, TypeError, StopIteration) as e:
                self.send(400, dict(error=str(e) or "잘못된 요청"))
            except OSError:
                self.send(500, dict(error="저장하지 못했습니다. 디스크 공간이나 폴더 권한을 확인한 뒤 다시 눌러 주세요."))
    return H


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = os.name != "nt"  # 윈도우에서는 이 설정이 남의 포트까지 빼앗는다


def run(a):
    """serve가 따로 띄우는 서버 본체. Claude Code의 명령 시간 제한과 무관하게 살아 있다."""
    R = Review(Path(a.dir))
    old = load_json(R.dir / "server.json") or {}
    token = old.get("token") or secrets.token_hex(24)  # 다시 열어도 기존 탭이 이어지도록 주소를 유지
    try:
        srv = Server(("127.0.0.1", old.get("port", 0)), handler(R, token))
    except OSError:
        srv = Server(("127.0.0.1", 0), handler(R, token))
    data = dict(dir=str(R.dir), port=srv.server_address[1], token=token)
    for f in (R.dir / "server.json", CURRENT):
        save_json(f, data)
        os.chmod(f, 0o600)

    def idle():
        seen, still = -1, 0
        while still < 120:  # 화면도 Claude도 두 시간 동안 소식이 없으면 스스로 종료
            time.sleep(60)
            seen, still = R.requests, still + 1 if seen == R.requests else 0
        srv.shutdown()
    threading.Thread(target=idle, daemon=True).start()
    try:
        srv.serve_forever(.1)
    finally:
        srv.server_close()
        for p in R.children:
            if p.poll() is None:
                p.terminate()
                p.wait()
        for f in R.dir.glob("변환중-*"):
            f.unlink()


class Offline(Exception):
    pass


def call(route, **d):
    c = load_json(CURRENT)
    if not c:
        raise Offline
    req = urllib.request.Request(f"http://127.0.0.1:{c['port']}{route}", json.dumps(d).encode(), {"X-Token": c["token"]})
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        return json.loads(opener.open(req, timeout=15).read())
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read())["error"]
        except (ValueError, KeyError, TypeError, OSError):
            raise Offline
        if e.code == 403:
            raise Offline
        sys.exit("오류: " + msg)
    except (OSError, ValueError, http.client.HTTPException):
        raise Offline


def show(r):
    names = {v["v"]: v["path"] for v in r["videos"]}
    if r["approved"]:
        print(f"[영상 검수] 사용자가 v{r['approved']} 영상을 최종 승인했습니다: {names[r['approved']]}")
    if r["items"]:
        print(f"[영상 검수] 메모 {len(r['items'])}개 (최신 영상: v{max(names)})")
    for i in r["items"]:
        t = f"{fmt(i['start'])} ({i['start']:.3f}초)"
        if i["end"] is not None:
            t += f" ~ {fmt(i['end'])} ({i['end']:.3f}초) 구간"
        print(f"\n#{i['id']} | v{i['v']} 기준 {t}\n  영상: {names[i['v']]}")
        if i["status"] == "working" or i.get("again"):
            print("  주의: 전에 이미 전달된 메모입니다. 처리하던 중이면 이어서 하고, 반영했다면 done만 표시하세요.")
        if i["x"] is not None:
            pos = f"가로 {i['x']:.1%}, 세로 {i['y']:.1%}"
            if i["w"]:
                pos += f"에서 시작하는 너비 {i['w']:.1%}, 높이 {i['h']:.1%} 상자"
            print(f"  화면 위치: {pos}")
        if i.get("image"):
            print(f"  표시된 캡처 ({fmt(i['shot_at'] if i.get('shot_at') is not None else i['start'])}): {i['image']}")
        chain = r["parents"][str(i["id"])]
        for p in chain:
            print(f"  앞선 대화: #{p['id']} 사용자 \"{p['text']}\" → Claude \"{p.get('reply', '')}\"")
        if chain:
            print(f"  (앞선 번호는 자동으로 닫혔으니 #{i['id']}만 done)")
        print(f"  요청{' (Claude 의견을 사용자가 승인)' if i.get('by') else ''}: {i['text']}")
    for i in r["questions"]:
        print(f"\n#{i['id']} 사용자 답변 대기 중: \"{i['text']}\" → 질문: \"{i['reply']}\"")
    if r["opinions"]:
        print("\n[Claude 의견에 대한 사용자 응답]")
        for i in r["opinions"]:
            print(f"- #{i['id']} {i['text']} → {i.get('answer', '답 없음')}")


def reviews():
    for f in BASE.glob("*/state.json"):
        s = load_json(f)
        if isinstance(s, dict) and s.get("videos") and "items" in s:
            yield f.parent, s


def serve(a):
    video = a.video and a.video.resolve()
    if video and not video.is_file():
        sys.exit(f"파일이 없습니다: {video}")
    BASE.mkdir(exist_ok=True)
    (BASE / ".gitignore").write_text("*\n")
    lock, until = BASE / "serve.lock", time.time() + 20
    while True:  # 동시에 두 번 열려도 서버는 하나만
        try:
            os.close(os.open(str(lock), os.O_CREAT | os.O_EXCL))
            break
        except FileExistsError:
            if time.time() > until:
                lock.unlink()
            time.sleep(.2)
    try:
        c = open_review(video)
    finally:
        if lock.exists():
            lock.unlink()
    url = f"http://127.0.0.1:{c['port']}/"
    print(f"검수 화면: {url}\n다음: pending으로 남은 메모를 확인하고, 의견이 있으면 suggest, 그다음 wait.", flush=True)
    for folder, s in reviews():
        if str(folder) != c["dir"] and left(s):
            print(f"참고: 이 폴더의 다른 검수 '{s['videos'][0]['name']}'에 끝나지 않은 메모 {left(s)}개가 있습니다.")
    try:
        HOME.mkdir(parents=True, exist_ok=True)
        LAST.write_text(str(Path.cwd()), encoding="utf-8")
    except OSError:
        pass
    if not a.no_open:
        webbrowser.open(url)


def open_review(video):
    folder, ver, changed = None, None, False
    if video:
        for f, s in reviews():
            for v in s["videos"]:
                if same(v["path"], video):
                    if v.get("stamp") == stamp(video):
                        folder, ver = f, v["v"]
                    else:
                        changed = True
        if changed and not folder:
            print("이름은 같지만 내용이 다른 영상이라 새 검수로 시작합니다.")
        folder = folder or Review.create(video).dir
    else:
        folder = Path((load_json(CURRENT) or {}).get("dir") or BASE / "없음")
        if folder not in [f for f, _ in reviews()]:
            hint = f" 최근에 검수한 폴더: {LAST.read_text(encoding='utf-8')}" if LAST.exists() else ""
            sys.exit("이 폴더에는 이어서 열 검수가 없습니다." + hint)
        ver = load_json(folder / "state.json")["videos"][-1]["v"]
    try:
        live = call("/api/pull", peek=True)["dir"] == str(folder)
        if not live:
            shut()
    except Offline:
        live = False
    if not live:
        opt = dict(start_new_session=True) if os.name != "nt" else dict(creationflags=0x00000200 | 0x08000000)
        with (BASE / "server.log").open("w", encoding="utf-8") as log:
            child = subprocess.Popen([sys.executable, str(HERE / "review.py"), "_run", str(folder)],
                                     stdin=subprocess.DEVNULL, stdout=log, stderr=log, **opt)
        for _ in range(100):
            time.sleep(.1)
            try:
                if call("/api/pull", peek=True)["dir"] == str(folder):
                    break
            except Offline:
                pass
            if child.poll() is not None:
                break
        else:
            child.kill()
        if child.poll() is not None:
            sys.exit("검수 화면을 열지 못했습니다.\n" + (BASE / "server.log").read_text(encoding="utf-8", errors="replace")[-800:])
    if ver:
        call("/api/open", v=ver)
    return load_json(CURRENT)


def wait(a):
    end, miss, conn = time.time() + a.timeout, 0, load_json(CURRENT)
    stuck = call("/api/pull", peek=True)["working"]
    if stuck:
        print(f"아직 '작업 중'인 메모가 있습니다: {', '.join(f'#{i}' for i in stuck)}")
        return print("반영했으면 done, 확인이 필요하면 ask로 표시한 뒤 wait를 다시 실행하세요. 내용은 pending으로 봅니다.")
    while time.time() < end:
        now = load_json(CURRENT)
        if conn and now and now["dir"] != conn["dir"]:
            sys.exit("이 폴더에서 다른 영상의 검수가 열려 기다리기를 끝냅니다.")
        try:
            r, miss = call("/api/pull"), 0
            if r["items"] or r["approved"]:
                return show(r)
        except Offline:
            miss += 1
            if miss > 5:
                sys.exit("검수 화면이 꺼져 있습니다. serve를 먼저 실행하세요.")
        time.sleep(1)
    print("아직 새 메모가 없습니다. wait를 다시 실행하세요.")


def pending(a):
    r = call("/api/pull", all=True)
    show(r)
    if not r["items"] and not r["approved"]:
        print("처리할 메모가 없습니다.")
    if r["drafts"]:
        print(f"\n아직 보내지 않은 메모가 {r['drafts']}개 있습니다. 화면의 '모은 메모 보내기'를 눌러 달라고 안내하세요.")


def update(status):
    def f(a):
        call("/api/update", id=a.id, status=status, reply=a.reply, at=getattr(a, "at", None))
        print(f"#{a.id} 완료로 표시했습니다." if status == "done" else f"#{a.id}에 질문을 남겼습니다. 답은 새 메모로 옵니다.")
    return f


def version(a):
    p = a.video.resolve()
    if not p.is_file():
        sys.exit(f"파일이 없습니다: {p}")
    print(f"수정본 v{call('/api/version', path=str(p))['v']} 등록")


def need_ffmpeg(video):
    if not video.is_file():
        sys.exit(f"파일이 없습니다: {video}")
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        sys.exit("ffmpeg가 필요합니다. 설치한 뒤 다시 실행하세요.")
    f = str(video.resolve())
    p = subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", f], capture_output=True)
    d = json.loads(p.stdout or b"{}")
    st = {s["codec_type"]: s for s in reversed(d.get("streams", []))}
    if "video" not in st:
        sys.exit("영상 파일이 아니거나 손상되었습니다.")
    return f, st, float(d["format"].get("duration") or 0)


def ffmpeg(*args):
    p = subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-y", *args], capture_output=True, text=True, encoding="utf-8", errors="replace")
    if p.returncode:
        sys.exit("ffmpeg 실패: " + p.stderr[-600:])
    return p.stderr


def clock(text):
    h, m, s = text.split(":")
    return int(h) * 3600 + int(m) * 60 + float(s)


def decoded(log):
    t = re.findall(r"time=(\d+:\d+:[\d.]+)", log)
    return clock(t[-1]) if t else 0.


def check(a):
    f, st, total = need_ffmpeg(a.video)
    NUM, out = r"(-?[\d.]+(?:e[-+]?\d+)?)", []

    def spans(log, key):
        # 끝까지 이어지는 구간은 end가 기록되지 않으므로 영상 끝으로 본다
        s = [max(0., float(x)) for x in re.findall(key + "_start: ?" + NUM, log)]
        e = [float(x) for x in re.findall(key + "_end: ?" + NUM, log)]
        return list(zip(s, e + [total] * (len(s) - len(e))))

    def length(s, log):
        tag = next((v for k, v in s.get("tags", {}).items() if k.upper().startswith("DURATION")), None)
        return float(s["duration"]) if s.get("duration") else clock(tag) if tag else decoded(log)
    vlog = ffmpeg("-i", f, "-map", "0:v:0", "-vf", "scale=320:-2,blackdetect=d=0.4:pix_th=0.08,freezedetect=n=-55dB:d=2", "-f", "null", "-")
    total = total or decoded(vlog)
    black = [(float(x), float(y)) for x, y in re.findall(f"black_start:{NUM} black_end:{NUM}", vlog)]
    freeze, quiet = spans(vlog, "freeze"), []
    if "audio" in st:
        alog = ffmpeg("-i", f, "-map", "0:a:0", "-af", "silencedetect=n=-45dB:d=1.5,ebur128=peak=true", "-f", "null", "-")
        quiet = spans(alog, "silence")
        tail = alog[alog.rindex("Summary:"):]
        lufs = float(re.search(r"I:\s+(-?[\d.]+|-?inf|nan)", tail)[1])
        peak = float(re.search(r"Peak:\s+(-?[\d.]+|-?inf|nan)", tail)[1])
        if not lufs > -69:
            out.append((None, None, "소리 트랙은 있지만 사실상 무음입니다."))
        elif abs(lufs + 14) > 3:
            out.append((None, None, f"전체 음량 {lufs:.1f} LUFS (유튜브 기준 약 -14). {'작습니다' if lufs < -14 else '큽니다'}."))
        if peak > -.5:
            out.append((None, None, f"최대 음량 {peak:.1f} dBTP. 소리가 찢어질 수 있습니다 (-1 이하 권장)."))
        va, aa = length(st["video"], vlog), length(st["audio"], alog)
        if abs(va - aa) > .3:
            out.append((None, None, f"화면({va:.1f}초)과 소리({aa:.1f}초)의 길이가 {abs(va - aa):.1f}초 다릅니다."))
    else:
        out.append((None, None, "소리 트랙이 없습니다."))
    told = list(black)
    for s, e in black:
        out.append((s, e, f"검은 화면 {e - s:.1f}초" + (" (시작·끝 부분)" if s < .1 or e > total - .1 else "")))
    for s, e in freeze:
        if any(x <= s + .1 and y >= e - .1 for x, y in black):
            continue
        hush = max([min(e, y) - max(s, x) for x, y in quiet] + [0])
        if hush >= 1.5:
            out.append((s, e, f"화면이 {e - s:.1f}초 멈춰 있고 그중 {hush:.1f}초는 소리도 없음"))
            told.append((s, e))
        elif e - s >= 8:
            out.append((s, e, f"같은 화면이 {e - s:.1f}초 이어짐"))
    for s, e in quiet:  # 이미 알린 구간을 뺀 나머지 무음
        rest = [(s, e)]
        for x, y in told:
            rest = [p for a1, b1 in rest for p in ((a1, min(b1, x)), (max(a1, y), b1)) if p[1] - p[0] > 0]
        out += [(x, y, f"소리 없음 {y - x:.1f}초") for x, y in rest if y - x >= 1.5]
    v = st["video"]
    W, H = v["width"], v["height"]
    if any(abs(int(q.get("rotation", 0))) % 180 == 90 for q in v.get("side_data_list", [])):
        W, H = H, W
    print(f"[자동 점검] {a.video.name} | {fmt(total)} | {W}x{H} | 발견 {len(out)}건")
    for s, e, t in sorted(out, key=lambda x: (x[0] is not None, x[0] or 0)):
        print("- " + (f"{fmt(s)}~{fmt(e)} ({s:.2f}~{e:.2f}초): " if s is not None else "전체: ") + t)
    print("기준: 검은 화면 0.4초, 무음 1.5초, 같은 화면 8초 이상(2초 이상 멈추면서 무음이면 함께 표시).")
    print("의도한 연출일 수 있으니 화면을 보고 판단하세요. 글자 깨짐, 오타, 배치는 찾지 못하니 frames로 직접 확인하세요.")


def frames(a):
    f, st, total = need_ffmpeg(a.video)
    if a.times:
        times = a.times[:24]
    else:
        total = total or decoded(ffmpeg("-i", f, "-map", "0:v:0", "-c", "copy", "-f", "null", "-"))
        times = [total * (i + .5) / 12 for i in range(12)]
    out = BASE / "frames" / f"{a.video.stem[:40]}-{time.strftime('%H%M%S')}-{secrets.token_hex(2)}.png"
    out.parent.mkdir(parents=True, exist_ok=True)
    (BASE / ".gitignore").write_text("*\n")
    with tempfile.TemporaryDirectory() as t:
        got = []
        for s in times:
            p = Path(t) / f"{len(got):03}.png"
            ffmpeg("-ss", f"{s:.3f}", "-i", f, "-map", "0:v:0", "-frames:v", "1", "-vf",
                   "scale=640:640:force_original_aspect_ratio=decrease,setsar=1,pad=iw+8:ih+8:4:4:white", str(p))
            if p.exists():
                got.append(s)
        if not got:
            sys.exit("그 시각에는 화면이 없습니다. 영상 길이를 확인하세요.")
        cols = min(3, len(got))
        ffmpeg("-i", str(Path(t) / "%03d.png"), "-frames:v", "1", "-vf", f"tile={cols}x{-(-len(got) // cols)}", str(out))
    print(f"{out}\n왼쪽 위부터 오른쪽으로: " + ", ".join(f"{s:.2f}초" for s in got))
    if len(got) < len(a.times):
        print("일부 시각은 영상 길이를 넘거나 24장을 넘어 빠졌습니다.")


def suggest(a):
    v = call("/api/pull", peek=True)["videos"][-1]
    if shutil.which("ffprobe"):
        total = need_ffmpeg(Path(v["path"]))[2]
        if total and max(a.start, a.end or 0) > total:
            sys.exit(f"영상 길이({total:.1f}초)를 넘는 시각입니다.")
    r = call("/api/items", v=v["v"], start=a.start, end=a.end, text=a.text, suggest=True)
    print(f"의견 #{r['id']}을 표시했습니다. 번호는 메모와 함께 이어집니다.")


def rules(a):
    print(f"[내 편집 기준] {RULES}")
    print(RULES.read_text(encoding="utf-8").strip() if RULES.exists() else "(아직 없음)")
    rows = []
    for x in HISTORY.read_text(encoding="utf-8", errors="replace").splitlines() if HISTORY.exists() else []:
        try:
            r = json.loads(x)
            rows.append(f"- {r['date']} {r['video']} {fmt(r['time'])} | {r['memo']} → {r['result']}")
        except (ValueError, KeyError, TypeError):
            pass
    rows = rows[-a.last:]
    print(f"\n[지난 메모 기록] 최근 {len(rows)}개", *rows, sep="\n")


def shut():
    """닫힌 것까지 확인한다. 종료 중인 서버에 다시 연결되지 않도록."""
    c = load_json(CURRENT)
    call("/api/stop")
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", c["port"]), 1).close()
        except OSError:
            return
        time.sleep(.05)


def stop(a):
    shut()
    print("검수 화면을 닫았습니다.")


def main():
    for s in (sys.stdout, sys.stderr):
        s.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = p.add_subparsers(dest="cmd", required=True, metavar="명령")

    def add(name, fn):
        q = sp.add_parser(name)
        q.set_defaults(fn=fn)
        return q
    add("check", check).add_argument("video", type=Path)
    q = add("frames", frames)
    q.add_argument("video", type=Path)
    q.add_argument("times", type=float, nargs="*")
    q = add("serve", serve)
    q.add_argument("video", type=Path, nargs="?")
    q.add_argument("--no-open", action="store_true", help="브라우저를 자동으로 열지 않음")
    add("_run", run).add_argument("dir")
    q = add("suggest", suggest)
    q.add_argument("start", type=float)
    q.add_argument("text")
    q.add_argument("--end", type=float)
    add("wait", wait).add_argument("--timeout", type=float, default=1700, help="기다릴 시간(초)")
    add("pending", pending)
    add("version", version).add_argument("video", type=Path)
    for n, s in (("done", "done"), ("ask", "question")):
        q = add(n, update(s))
        q.add_argument("id", type=int)
        q.add_argument("--reply", required=True)
        if n == "done":
            q.add_argument("--at", type=float)
    add("rules", rules).add_argument("--last", type=int, default=40)
    add("stop", stop)
    a = p.parse_args()
    try:
        a.fn(a)
    except Offline:
        sys.exit("검수 화면이 꺼져 있습니다. serve를 먼저 실행하세요.")


if __name__ == "__main__":
    main()
