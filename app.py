# -*- coding: utf-8 -*-
"""陪玩台：一个独立的本机服务，不依赖 AstrBot。

能力：
- 看得见你的屏幕（截图 → 模型看图）
- 按住说话 / 打字 → 本地 SenseVoice 转写 → DeepSeek 回答 → Edge TTS 说话
- 可选「自动观战」：屏幕变化够大时才吭声，有冷却

端口只绑 127.0.0.1，外网访问不到。
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import subprocess
import tempfile
import time
from pathlib import Path

import edge_tts
import httpx
from aiohttp import web
from PIL import ImageGrab

import wincap

BASE_DIR = Path(__file__).resolve().parent
CFG_PATH = BASE_DIR / "config.json"

DEFAULT_CFG = {
    "port": 7861,
    # 任何 OpenAI 兼容接口都能用：DeepSeek / 硅基流动 / Ollama / vLLM ...
    "api_base": "https://api.deepseek.com/v1",
    "api_key": "",
    "model": "deepseek-flash",
    # 有些服务商（如 DeepSeek）支持关思考；陪玩要的是快
    "disable_thinking": True,
    "voice": "zh-CN-XiaoxiaoNeural",
    "screen_max_width": 1024,
    "preview_max_width": 960,
    "max_answer_tokens": 900,
    "watch_min_gap_sec": 90,
    "watch_diff_threshold": 0.06,
    "history_turns": 6,
    "persona_file": "persona.md",
    # 留空则自动探测；没装 SenseVoice 也能跑，只是没有语音输入
    "stt_model": "",
    "ffmpeg": "",
}

COMPANION_RULES = """

【陪玩模式】
你现在不是在 QQ 上，是在主人的电脑里陪他打游戏，你能看见他的屏幕。
- 说话短，一到两句，像在旁边看的人，不是解说员。
- 看到画面里的东西再说，画面里没有的别编。
- 他打得好的时候可以夸，死了可以笑，卡关给一句真建议，别长篇攻略。
- 不要自称 AI，不要说「作为陪玩」。
"""


def load_cfg() -> dict:
    cfg = dict(DEFAULT_CFG)
    if CFG_PATH.is_file():
        try:
            cfg.update(json.loads(CFG_PATH.read_text(encoding="utf-8")))
        except Exception:  # noqa: BLE001
            print("[companion] config.json 解析失败，用默认值")

    # 环境变量优先，方便容器 / DSH 注入
    env_map = {
        "COMPANION_PORT": "port",
        "COMPANION_API_BASE": "api_base",
        "COMPANION_API_KEY": "api_key",
        "COMPANION_MODEL": "model",
        "COMPANION_VOICE": "voice",
        "COMPANION_PERSONA": "persona_file",
        "COMPANION_FFMPEG": "ffmpeg",
        "COMPANION_STT_MODEL": "stt_model",
    }
    for env, key in env_map.items():
        val = os.environ.get(env)
        if val:
            cfg[key] = val
    if not cfg.get("api_key"):
        cfg["api_key"] = os.environ.get("OPENAI_API_KEY", "")
    if os.environ.get("OPENAI_BASE_URL"):
        cfg["api_base"] = os.environ["OPENAI_BASE_URL"]
    return cfg


def load_api_key(cfg: dict) -> str:
    return str(cfg.get("api_key") or "").strip()


def resolve_ffmpeg(cfg: dict) -> str:
    """优先配置，其次 PATH，最后程序目录下的 tools/。"""
    import shutil

    cand = (cfg.get("ffmpeg") or "").strip()
    if cand and Path(cand).is_file():
        return cand
    found = shutil.which("ffmpeg")
    if found:
        return found
    for guess in (
        BASE_DIR / "tools" / "ffmpeg.exe",
        BASE_DIR / "tools" / "ffmpeg",
        Path("/usr/bin/ffmpeg"),
    ):
        if Path(guess).is_file():
            return str(guess)
    return "ffmpeg"


def resolve_stt_model(cfg: dict) -> str:
    """SenseVoice 模型目录：配置 > 程序目录 models/ > 常见共享位置。"""
    cand = (cfg.get("stt_model") or "").strip()
    if cand and Path(cand).is_dir():
        return cand
    for guess in (
        BASE_DIR / "models" / "sensevoice",
    ):
        if Path(guess).is_dir():
            return str(guess)
    return ""


def capture(max_width: int, quality: int = 74) -> bytes:
    img = ImageGrab.grab()
    w, h = img.size
    if w > max_width:
        img = img.resize((max_width, int(h * max_width / w)))
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


def normalize_image(raw: bytes, max_width: int) -> bytes:
    """把用户上传的图统一成 JPEG（限宽），顺便挡掉非图片。"""
    from PIL import Image

    img = Image.open(io.BytesIO(raw))
    img.load()
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    w, h = img.size
    if w > max_width:
        img = img.resize((max_width, int(h * max_width / w)))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=82)
    return buf.getvalue()


def screen_signature() -> float:
    """缩略图的灰度指纹，用来判断画面变化大不大。"""
    img = ImageGrab.grab().convert("L").resize((32, 18))
    px = list(img.getdata())
    return sum(px) / len(px)


class Companion:
    def __init__(self, cfg: dict, api_key: str) -> None:
        self.cfg = cfg
        self.api_key = api_key
        self.history: list[dict] = []
        self.last_watch = 0.0
        self.last_sig: float | None = None
        self.model = None
        self.model_ready = asyncio.Event()
        self.stt_ready = False
        self.target_hwnd = int(cfg.get("target_hwnd") or 0)
        self.target_title = ""
        if self.target_hwnd:
            try:
                for w in wincap.list_windows():
                    if w["hwnd"] == self.target_hwnd:
                        self.target_title = f"{w['title']}（{w['proc']}）"
                        break
            except Exception:  # noqa: BLE001
                pass

    def capture_current(self, max_width: int, quality: int = 74) -> bytes:
        """有选定窗口就抓那个窗口，否则整屏。"""
        if self.target_hwnd:
            data = wincap.capture_window(self.target_hwnd, max_width, quality)
            if data:
                return data
        return capture(max_width, quality)

    def set_target(self, hwnd: int, title: str = "") -> None:
        self.target_hwnd = int(hwnd or 0)
        self.target_title = title if self.target_hwnd else ""
        self.cfg["target_hwnd"] = self.target_hwnd
        try:
            CFG_PATH.write_text(
                json.dumps(self.cfg, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except Exception:  # noqa: BLE001
            print("[companion] 保存 target_hwnd 失败")

    async def load_model(self) -> None:
        loop = asyncio.get_running_loop()
        try:
            from funasr_onnx import SenseVoiceSmall

            model_dir = resolve_stt_model(self.cfg)
            if not model_dir:
                print("[companion] 没找到 SenseVoice 模型，语音输入禁用（文字/截图不受影响）")
                return
            self.model = await loop.run_in_executor(
                None, lambda: SenseVoiceSmall(model_dir, quantize=True, batch_size=4)
            )
            self.stt_ready = True
            print("[companion] SenseVoice 已加载")
        except ImportError:
            print("[companion] 没装 funasr_onnx，语音输入禁用（文字/截图不受影响）")
        except Exception as exc:  # noqa: BLE001
            print(f"[companion] SenseVoice 加载失败：{exc}")
        finally:
            self.model_ready.set()

    async def transcribe(self, audio_bytes: bytes, suffix: str) -> str:
        await self.model_ready.wait()
        if self.model is None:
            return ""
        work = Path(tempfile.mkdtemp(prefix="companion-"))
        try:
            raw = work / f"in{suffix}"
            raw.write_bytes(audio_bytes)
            wav = work / "in.wav"
            subprocess.run(
                [
                    resolve_ffmpeg(self.cfg), "-y", "-v", "error",
                    "-i", str(raw),
                    "-ac", "1", "-ar", "16000", "-vn",
                    str(wav),
                ],
                check=True, timeout=120, capture_output=True,
            )
            loop = asyncio.get_running_loop()
            res = await loop.run_in_executor(
                None, lambda: self.model(str(wav), language="auto", use_itn=True)
            )
            from funasr_onnx.utils.postprocess_utils import rich_transcription_postprocess

            return rich_transcription_postprocess(res[0]).strip()
        except Exception as exc:  # noqa: BLE001
            print(f"[companion] 转写失败：{exc}")
            return ""
        finally:
            import shutil

            shutil.rmtree(work, ignore_errors=True)

    async def answer(self, question: str, image_b64: str) -> str:
        content: list[dict] = []
        if question:
            content.append({"type": "text", "text": question})
        if image_b64:
            content.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:image/jpeg;base64,{image_b64}"},
                }
            )
        if not content:
            return ""

        messages = [
            {"role": "system", "content": self.system_prompt},
            *self.history[-self.cfg["history_turns"] * 2 :],
            {"role": "user", "content": content},
        ]
        payload = {
            "model": self.cfg["model"],
            "messages": messages,
            "max_tokens": self.cfg["max_answer_tokens"],
        }
        if self.cfg.get("disable_thinking", True):
            # 陪玩要的是快，思考过程只会拖慢响应还白烧 token
            payload["thinking"] = {"type": "disabled"}
        text = ""
        usage_info = ""
        for attempt in range(2):
            async with httpx.AsyncClient(timeout=90) as client:
                resp = await client.post(
                    self.cfg.get("api_base", "https://api.deepseek.com/v1").rstrip("/")
                    + "/chat/completions",
                    headers={"Authorization": f"Bearer {self.api_key}"},
                    json=payload,
                )
                data = resp.json()
            if "choices" not in data:
                raise RuntimeError(f"模型返回异常：{str(data)[:200]}")
            text = (data["choices"][0]["message"].get("content") or "").strip()
            usage = data.get("usage") or {}
            usage_info = (
                f"reasoning={usage.get('completion_tokens_details', {}).get('reasoning_tokens')} "
                f"out={usage.get('completion_tokens')}"
            )
            if text:
                break
            # 思考过程吃光了额度：加预算再来一次，并催它别想太久
            print(f"[companion] 回答为空（{usage_info}），加大额度重试")
            payload = dict(payload)
            payload["max_tokens"] = int(self.cfg["max_answer_tokens"]) + 800
            payload["messages"] = messages + [
                {"role": "user", "content": "（直接说结论，别想太久，一两句话）"}
            ]

        if not text:
            print(f"[companion] 两次都空（{usage_info}）")
            text = "嗯…我刚才走神了，你再说一遍？"

        self.history.append({"role": "user", "content": question or "[看了一眼屏幕]"})
        self.history.append({"role": "assistant", "content": text})
        return text

    async def say(self, text: str) -> bytes:
        if not text:
            return b""
        work = Path(tempfile.mkdtemp(prefix="companion-tts-"))
        try:
            out = work / "out.mp3"
            await edge_tts.Communicate(text, self.cfg["voice"]).save(str(out))
            return out.read_bytes()
        except Exception as exc:  # noqa: BLE001
            print(f"[companion] TTS 失败：{exc}")
            return b""
        finally:
            import shutil

            shutil.rmtree(work, ignore_errors=True)

    @property
    def system_prompt(self) -> str:
        return self.persona_text + COMPANION_RULES

    def reload_persona(self) -> None:
        name = self.cfg.get("persona_file") or "persona.md"
        p = Path(name)
        if not p.is_absolute():
            p = BASE_DIR / p
        if p.is_file():
            self.persona_text = p.read_text(encoding="utf-8")
        else:
            self.persona_text = (
                "你是主人的陪玩搭子，正在他的电脑里陪他打游戏。"
                "说话短、口语、有一点点欠，但不烦人。"
            )
            print(f"[companion] 没找到 {p.name}，用内置人格兜底")


def make_app(comp: Companion) -> web.Application:
    app = web.Application(client_max_size=64 * 1024 * 1024)
    app["comp"] = comp

    async def api_tts(request: web.Request) -> web.StreamResponse:
        """边合成边推流：浏览器拿到第一批音频就能开口，不用等整段。"""
        text = (request.query.get("text") or "").strip()[:500]
        if not text:
            return web.Response(status=400, text="empty text")
        resp = web.StreamResponse(
            headers={"Content-Type": "audio/mpeg", "Cache-Control": "no-store"}
        )
        await resp.prepare(request)
        try:
            comm = edge_tts.Communicate(text, comp.cfg["voice"])
            async for chunk in comm.stream():
                if chunk.get("type") == "audio" and chunk.get("data"):
                    await resp.write(chunk["data"])
            await resp.write_eof()
        except Exception as exc:  # noqa: BLE001
            print(f"[companion] 流式 TTS 中断：{exc}")
        return resp

    async def index(request: web.Request) -> web.Response:
        html = (BASE_DIR / "static" / "index.html").read_text(encoding="utf-8")
        return web.Response(
            text=html,
            content_type="text/html",
            charset="utf-8",
            headers={"Cache-Control": "no-store"},
        )

    async def api_screen(request: web.Request) -> web.Response:
        img = await asyncio.get_running_loop().run_in_executor(
            None, comp.capture_current, comp.cfg["preview_max_width"], 66
        )
        return web.Response(body=img, content_type="image/jpeg")

    async def api_ask(request: web.Request) -> web.Response:
        started = time.time()
        question = ""
        audio_bytes = b""
        image_bytes = b""
        filename = ""
        suffix = ".webm"
        reader = await request.multipart()
        while True:
            part = await reader.next()
            if part is None:
                break
            if part.name == "audio":
                audio_bytes = await part.read()
                if part.filename and "." in part.filename:
                    suffix = "." + part.filename.rsplit(".", 1)[1]
            elif part.name == "image":
                image_bytes = await part.read()
                filename = part.filename or "image"
            elif part.name == "text":
                question = (await part.text()).strip()

        t_asr = time.time()
        if audio_bytes:
            spoken = await comp.transcribe(audio_bytes, suffix)
            if spoken:
                question = spoken
        print(f'[timing] asr={int((time.time()-t_asr)*1000)}ms', flush=True)
        if not question and not image_bytes:
            return web.json_response({"error": "没听清，再说一次"}, status=400)

        loop = asyncio.get_running_loop()
        if image_bytes:
            # 主人自己发的图，优先用它，不再截屏
            try:
                img = await loop.run_in_executor(
                    None, normalize_image, image_bytes, comp.cfg["screen_max_width"]
                )
            except Exception as exc:  # noqa: BLE001
                return web.json_response(
                    {"error": f"这张图打不开（{exc}）"}, status=400
                )
            used = f"图片：{filename}"
        else:
            img = await loop.run_in_executor(
                None, comp.capture_current, comp.cfg["screen_max_width"]
            )
            used = "屏幕"

        img_b64 = base64.b64encode(img).decode()
        t_llm = time.time()
        prompt = question or "看看这张图，说点什么"
        answer = await comp.answer(prompt, img_b64)
        print(f'[timing] llm={int((time.time()-t_llm)*1000)}ms', flush=True)
        return web.json_response(
            {
                "question": question,
                "answer": answer,
                "source": used,
                "ms": int((time.time() - started) * 1000),
            }
        )

    async def api_shutdown(request: web.Request) -> web.Response:
        print("[companion] 收到退出请求，准备关闭", flush=True)
        asyncio.get_running_loop().call_later(0.4, os._exit, 0)
        return web.json_response({"ok": True, "message": "已退出"})

    async def api_watch(request: web.Request) -> web.Response:
        now = time.time()
        if now - comp.last_watch < comp.cfg["watch_min_gap_sec"]:
            return web.json_response({"skip": True, "reason": "冷却中"})
        sig = await asyncio.get_running_loop().run_in_executor(None, screen_signature)
        prev = comp.last_sig
        comp.last_sig = sig
        if prev is not None and abs(sig - prev) < comp.cfg["watch_diff_threshold"] * 255:
            return web.json_response({"skip": True, "reason": "画面没怎么变"})

        img = await asyncio.get_running_loop().run_in_executor(
            None, comp.capture_current, comp.cfg["screen_max_width"]
        )
        text = await comp.answer(
            "（你正看着主人的屏幕，自己找个话头说一句，不超过两句）",
            base64.b64encode(img).decode(),
        )
        comp.last_watch = now
        return web.json_response({"skip": False, "answer": text})

    async def api_windows(request: web.Request) -> web.Response:
        try:
            wins = await asyncio.get_running_loop().run_in_executor(
                None, wincap.list_windows
            )
        except Exception as exc:  # noqa: BLE001
            return web.json_response({"error": str(exc)}, status=500)
        return web.json_response(
            {"windows": wins, "current": comp.target_hwnd}
        )

    async def api_target_get(request: web.Request) -> web.Response:
        return web.json_response(
            {"hwnd": comp.target_hwnd, "title": comp.target_title}
        )

    async def api_target_set(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}
        hwnd = int(body.get("hwnd") or 0)
        title = str(body.get("title") or "")
        comp.set_target(hwnd, title)
        print(f"[companion] 捕获目标 -> {hwnd} {title}", flush=True)
        return web.json_response({"ok": True, "hwnd": comp.target_hwnd})

    async def api_health(request: web.Request) -> web.Response:
        return web.json_response(
            {
                "ok": True,
                "model_ready": comp.model is not None,
                "stt_ready": comp.model is not None,
                "persona_chars": len(comp.persona_text),
                "target": {
                    "hwnd": comp.target_hwnd,
                    "title": comp.target_title,
                    "alive": wincap.is_alive(comp.target_hwnd),
                },
            }
        )

    async def api_reload(request: web.Request) -> web.Response:
        comp.reload_persona()
        return web.json_response({"ok": True, "persona_chars": len(comp.persona_text)})

    app.router.add_get("/", index)
    app.router.add_get("/api/screen", api_screen)
    app.router.add_get("/api/tts", api_tts)
    app.router.add_post("/api/ask", api_ask)
    app.router.add_post("/api/watch", api_watch)
    app.router.add_get("/api/windows", api_windows)
    app.router.add_get("/api/target", api_target_get)
    app.router.add_post("/api/target", api_target_set)
    app.router.add_get("/api/health", api_health)
    app.router.add_post("/api/reload", api_reload)
    app.router.add_post("/api/shutdown", api_shutdown)
    app.router.add_static("/static/", BASE_DIR / "static")
    return app


async def main() -> None:
    cfg = load_cfg()
    key = load_api_key(cfg)
    if not key:
        print("[companion] 没有可用的 API key：填 config.json 或设置 COMPANION_API_KEY")
        return
    comp = Companion(cfg, key)
    comp.reload_persona()
    if not comp.persona_text:
        print("[companion] 找不到 persona.md，先跑 export_persona.py")
        return
    print(f"[companion] 人格 {len(comp.persona_text)} 字，端口 {cfg['port']}")

    runner = web.AppRunner(make_app(comp))
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", int(cfg["port"]))
    await site.start()
    print(f"[companion] 打开 http://127.0.0.1:{cfg['port']}/ 开始陪玩")

    asyncio.create_task(comp.load_model())
    try:
        while True:
            await asyncio.sleep(3600)
    finally:
        await runner.cleanup()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n[companion] 已退出")
