#!/usr/bin/env python3
"""Co-op 投递台 · 本机 AI 接单程序（Claude 2026-11-29）

网页点"生成"时，会在数据库 aijobs 集合里放一条 {prompt, status:"queued"}。
这个程序每几秒看一次队列，领到任务后在本机跑 AI，把结果写回同一条（status:"done", text）。
- 先用本机 Claude Code 命令行（要先在终端登录一次）；没登录就用 Codex（ChatGPT 账号）。
- 只要这台 Mac 开着、程序在跑，任何设备上的网页都能直接生成。

运行：python3 -I ai_worker.py        （Ctrl+C 停止）
日志：Coop_Board/reports/ai-worker.log
"""
import json, os, subprocess, sys, tempfile, time, datetime, pathlib, glob

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import coopdb  # noqa: E402

LOG = HERE.parent / "reports" / "ai-worker.log"
CODEX = "/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex"
POLL = 4
MAX_AGE_MIN = 15


def log(msg):
    LOG.parent.mkdir(exist_ok=True)
    line = f"{datetime.datetime.now():%F %T} ｜ {msg}"
    print(line, flush=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def rpc(fn, body):
    import urllib.request, urllib.error
    req = urllib.request.Request(coopdb.URL + fn, data=json.dumps(body).encode(), method="POST",
                                 headers={"apikey": coopdb.ANON, "Authorization": "Bearer " + coopdb.ANON,
                                          "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"{e.code} {e.read().decode(errors='replace')[:200]}")


def claude_bin():
    for p in sorted(glob.glob(os.path.expanduser(
            "~/Library/Application Support/Claude/claude-code/*/*/claude.app/Contents/MacOS/claude")), reverse=True):
        return p
    return None


def claude_ready(path):
    try:
        r = subprocess.run([path, "-p", "--max-turns", "1", "--tools", "", "Reply OK"], input="", capture_output=True,
                           text=True, timeout=60, cwd=tempfile.gettempdir())
        return r.returncode == 0 and "login" not in (r.stdout + r.stderr).lower()
    except Exception:
        return False


def run_claude(path, prompt):
    r = subprocess.run([path, "-p", "--model", "claude-opus-5-5", "--max-turns", "1", "--tools", "",
                        "--no-session-persistence"], input=prompt, capture_output=True, text=True, timeout=600,
                       cwd=tempfile.gettempdir())
    if r.returncode != 0 or not r.stdout.strip():
        raise RuntimeError("Claude 没有返回结果：" + (r.stderr or r.stdout)[-300:])
    return r.stdout, "claude-opus-5-5"


def run_codex(prompt):
    with tempfile.TemporaryDirectory() as d:
        out = pathlib.Path(d) / "out.txt"
        full = ("只输出最终答案本身，不要运行命令、不要读写文件、不要解释过程。\n\n" + prompt)
        r = subprocess.run([CODEX, "exec", "--skip-git-repo-check", "-s", "read-only", "-C", d,
                            "-m", "gpt-6.2-sol", "-c", 'model_reasoning_effort="high"', "-o", str(out), "-"],
                           input=full, capture_output=True, text=True, timeout=600)
        text = out.read_text(encoding="utf-8") if out.exists() else ""
        if not text.strip():
            raise RuntimeError("Codex 没有返回结果：" + (r.stderr or r.stdout)[-300:])
        return text, "gpt-6.2-sol (Codex)"


def main():
    key = coopdb.key()
    cb = claude_bin()
    use_claude = bool(cb and claude_ready(cb))
    log("本机接单程序启动，引擎：" + ("Claude Code" if use_claude else "Codex（Claude 命令行未登录）"))
    last_check = time.time()
    while True:
        try:
            if not use_claude and cb and time.time() - last_check > 600:
                last_check = time.time()
                if claude_ready(cb):
                    use_claude = True
                    log("检测到 Claude 命令行已登录，改用 Claude")
            jobs = rpc("coop_ai_read", {"p_key": key, "p_collection": "aijobs"})
            now = datetime.datetime.now(datetime.timezone.utc)
            for j in jobs:
                d = j["data"]
                if d.get("status") != "queued":
                    continue
                try:
                    age = (now - datetime.datetime.fromisoformat(d.get("createdAt", "").replace("Z", "+00:00"))).total_seconds() / 60
                except Exception:
                    age = 0
                if age > MAX_AGE_MIN:
                    continue
                try:
                    rpc("coop_ai_write", {"p_key": key, "p_who": "mac-worker", "p_writes": [
                        {"op": "update", "collection": "aijobs", "doc_id": j["doc_id"], "if_version": j["version"],
                         "data": {"status": "running", "startedAt": now.isoformat(), "engine": "mac"}}]})
                except RuntimeError:
                    continue  # 别的接单程序已经领走
                log(f"领到 {j['doc_id']}（{d.get('purpose', '')}），提示词 {len(d.get('prompt', ''))} 字")
                t0 = time.time()
                try:
                    text, model = run_claude(cb, d["prompt"]) if use_claude else run_codex(d["prompt"])
                    patch = {"status": "done", "text": text, "model_used": model, "doneAt": datetime.datetime.now(datetime.timezone.utc).isoformat()}
                    log(f"完成 {j['doc_id']}，用 {model}，{time.time() - t0:.0f} 秒")
                except Exception as e:
                    patch = {"status": "failed", "error": str(e)[:300]}
                    log(f"失败 {j['doc_id']}：{e}")
                cur = rpc("coop_ai_read", {"p_key": key, "p_collection": "aijobs", "p_doc_id": j["doc_id"]})
                if cur:
                    rpc("coop_ai_write", {"p_key": key, "p_who": "mac-worker", "p_writes": [
                        {"op": "update", "collection": "aijobs", "doc_id": j["doc_id"], "if_version": cur[0]["version"], "data": patch}]})
        except KeyboardInterrupt:
            log("停止"); return
        except Exception as e:
            log("出错（继续）：" + str(e)[:200])
            time.sleep(15)
        time.sleep(POLL)


if __name__ == "__main__":
    main()
