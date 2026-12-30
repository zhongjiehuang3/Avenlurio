import asyncio
import contextlib
import fcntl
import logging

from aiohttp import WSCloseCode, WSMsgType, web


MICROPHONE_RATE = 16000
MICROPHONE_FRAME_SIZE = MICROPHONE_RATE // 100 * 2  # 10 ms of mono S16LE
VOICE_IDLE_TIMEOUT = 8
VOICE_WRITE_TIMEOUT = 3


async def stop_process(process, *, timeout=2):
    if process is None:
        return
    if process.stdin is not None:
        process.stdin.close()
    if process.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            process.terminate()
        try:
            await asyncio.wait_for(process.communicate(), timeout)
        except asyncio.TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.communicate()
    if process.stdin is not None:
        # communicate() without input can leave a broken pipe unobserved if
        # the user disconnects with microphone data still queued.
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            await process.stdin.wait_closed()


async def wait_for_socket(process, path):
    for _ in range(60):
        if path.is_socket():
            return
        if process.returncode is not None:
            break
        await asyncio.sleep(0.05)
    raise RuntimeError(f"Could not create {path.name} socket")


class DesktopServices:
    def __init__(self, runtime, cache, env):
        self.bus_socket = runtime / "bus"
        self.pulse_socket = runtime / "audio.sock"
        xdg_runtime = runtime / "xdg"
        xdg_runtime.mkdir(mode=0o700)
        self.config = cache / "config"
        self.data = cache / "data"
        self.env = {
            **env,
            "DBUS_SESSION_BUS_ADDRESS": f"unix:path={self.bus_socket}",
            "XDG_RUNTIME_DIR": str(xdg_runtime),
            "XDG_CONFIG_HOME": str(self.config),
            "XDG_DATA_HOME": str(self.data),
            "PULSE_SERVER": f"unix:{self.pulse_socket}",
            "PULSE_SINK": "ave",
            "PULSE_SOURCE": "ave_microphone",
        }
        self.bus = self.sound = self.clipboard = self.audio_task = None
        self.microphone_task = None
        self.retiring = set()
        self.input_lock = asyncio.Lock()
        self.sound_lock = asyncio.Lock()

    async def spawn(
        self, *args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL
    ):
        return await asyncio.create_subprocess_exec(
            *args,
            env=self.env,
            stdin=stdin,
            stdout=stdout,
            stderr=asyncio.subprocess.DEVNULL,
        )

    async def command(self, *args):
        process = await self.spawn(*args, stdout=asyncio.subprocess.PIPE)
        try:
            output, _ = await asyncio.wait_for(process.communicate(), 3)
            if process.returncode != 0:
                raise RuntimeError(f"{args[0]} failed")
            return output
        finally:
            await stop_process(process)

    async def start(self):
        self.bus = await self.spawn(
            "dbus-daemon",
            "--session",
            "--nofork",
            "--nopidfile",
            f"--address={self.env['DBUS_SESSION_BUS_ADDRESS']}",
        )
        await wait_for_socket(self.bus, self.bus_socket)
        await self.ensure_sound()

    async def ensure_sound(self):
        async with self.sound_lock:
            if self.sound and self.sound.returncode is None and self.pulse_socket.is_socket():
                return
            await stop_process(self.sound)
            self.pulse_socket.unlink(missing_ok=True)
            self.sound = await self.spawn(
                "pulseaudio",
                "--daemonize=no",
                "--exit-idle-time=-1",
                "--use-pid-file=no",
                "--disable-shm=yes",
                "-n",
                "-L",
                # Keep the virtual devices on a short clock even before a web
                # page starts consuming the microphone or playing a reply.
                "module-null-sink sink_name=ave format=s16le rate=48000 channels=2 norewinds=1",
                "-L",
                f"module-null-sink sink_name=ave_mic format=s16le rate={MICROPHONE_RATE} channels=1 norewinds=1",
                "-L",
                "module-remap-source master=ave_mic.monitor source_name=ave_microphone source_properties=device.description=Ave_Microphone",
                "-L",
                f"module-native-protocol-unix socket={self.pulse_socket} auth-anonymous=1",
            )
            try:
                await wait_for_socket(self.sound, self.pulse_socket)
                await self.command("pactl", "set-default-source", "ave_microphone")
            except (OSError, RuntimeError, asyncio.TimeoutError, asyncio.CancelledError):
                await stop_process(self.sound)
                raise

    async def paste(self, text, submit):
        async with self.input_lock:
            await stop_process(self.clipboard)
            payload = text.encode()
            self.clipboard = await self.spawn(
                "xclip",
                "-selection",
                "clipboard",
                "-i",
                "-quiet",
                stdin=asyncio.subprocess.PIPE,
            )
            self.clipboard.stdin.write(payload)
            await self.clipboard.stdin.drain()
            self.clipboard.stdin.close()
            await self.clipboard.stdin.wait_closed()
            for _ in range(12):
                try:
                    selected = await self.command("xclip", "-selection", "clipboard", "-o")
                    if selected == payload:
                        break
                except RuntimeError:
                    pass
                await asyncio.sleep(0.025)
            else:
                raise RuntimeError("Could not set the session clipboard")
            if submit:
                keys = ("ctrl+v", "Return")
            else:
                keys = ("ctrl+v",)
            await self.command("xdotool", "key", "--clearmodifiers", "--delay", "100", *keys)

    async def finish_voice(self, slot, ws, process, tasks=()):
        # A simultaneous display disconnect can cancel the HTTP handler while
        # it is already draining the audio pipe. Give cleanup its own lifetime
        # and keep the slot occupied until the child has actually exited.
        async def retire():
            try:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                await stop_process(process)
            finally:
                if ws.prepared:
                    await ws.close(drain=False)

        cleanup = asyncio.create_task(retire())
        setattr(self, slot, cleanup)
        self.retiring.add(cleanup)
        cleanup.add_done_callback(self.retiring.discard)
        await asyncio.shield(cleanup)

    async def audio(self, request):
        if self.audio_task is not None and not self.audio_task.done():
            raise web.HTTPConflict()
        self.audio_task = asyncio.current_task()
        ws = web.WebSocketResponse(
            timeout=2, heartbeat=25, protocols=("binary",), max_msg_size=256, compress=False
        )
        capture = None
        tasks = []

        async def send():
            try:
                while chunk := await asyncio.wait_for(
                    capture.stdout.read(8192), VOICE_IDLE_TIMEOUT
                ):
                    await asyncio.wait_for(ws.send_bytes(chunk), VOICE_WRITE_TIMEOUT)
            except asyncio.TimeoutError:
                logging.warning("Session audio capture or delivery stalled")

        async def receive():
            async for _ in ws:
                pass

        try:
            await self.ensure_sound()
            capture = await self.spawn(
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-nostdin",
                "-f",
                "pulse",
                # The input is a known PCM device. Avoid a long stream probe.
                "-probesize",
                "32",
                "-analyzeduration",
                "1",
                "-fragment_size",
                "3840",
                "-i",
                "ave.monitor",
                # A steady sample clock avoids gaps from PulseAudio's
                # wall-clock timestamps when the capture thread wakes late.
                "-af",
                "asetpts=N/SR/TB",
                "-c:a",
                "libopus",
                "-application",
                "audio",
                "-b:a",
                "96k",
                "-frame_duration",
                "20",
                "-f",
                "webm",
                "-live",
                "1",
                "-cluster_time_limit",
                "40",
                "-flush_packets",
                "1",
                "pipe:1",
                stdout=asyncio.subprocess.PIPE,
            )
            await ws.prepare(request)
            tasks = [asyncio.create_task(run()) for run in (send, receive)]
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        except (OSError, RuntimeError, asyncio.TimeoutError):
            if not ws.prepared:
                raise web.HTTPServiceUnavailable() from None
        finally:
            await self.finish_voice("audio_task", ws, capture, tasks)
        if capture and capture.returncode not in (0, -15, -9, 255):
            logging.warning("Session audio capture ended with exit code %s", capture.returncode)
        return ws

    async def microphone(self, request):
        if self.microphone_task is not None and not self.microphone_task.done():
            raise web.HTTPConflict()
        self.microphone_task = asyncio.current_task()
        ws = web.WebSocketResponse(
            timeout=2,
            receive_timeout=VOICE_IDLE_TIMEOUT,
            heartbeat=25,
            protocols=("binary",),
            max_msg_size=1024,
            compress=False,
        )
        playback = None
        try:
            await self.ensure_sound()
            playback = await self.spawn(
                "pacat",
                "--playback",
                "--device=ave_mic",
                "--raw",
                "--format=s16le",
                f"--rate={MICROPHONE_RATE}",
                "--channels=1",
                "--latency-msec=32",
                "--process-time-msec=8",
                stdin=asyncio.subprocess.PIPE,
            )
            pipe = playback.stdin.transport.get_extra_info("pipe")
            if pipe is not None:
                with contextlib.suppress(OSError):
                    fcntl.fcntl(pipe, fcntl.F_SETPIPE_SZ, 4096)
            playback.stdin.transport.set_write_buffer_limits(high=MICROPHONE_FRAME_SIZE * 3)
            await ws.prepare(request)
            clock = asyncio.get_running_loop().time
            acknowledge_at = clock()
            received = 0
            async for message in ws:
                # Existing clients send 20 ms. New clients start that way,
                # then switch to 10 ms on the first numbered receipt.
                if message.type != WSMsgType.BINARY or len(message.data) not in (
                    MICROPHONE_FRAME_SIZE,
                    2 * MICROPHONE_FRAME_SIZE,
                ):
                    await ws.close(code=WSCloseCode.UNSUPPORTED_DATA, drain=False)
                    break
                playback.stdin.write(message.data)
                await asyncio.wait_for(playback.stdin.drain(), 1)
                received = (received + 1) & 0xFFFFFFFF
                now = clock()
                if now >= acknowledge_at:
                    # Count only actual writes. No audio or timestamps in replies.
                    legacy = len(message.data) == 2 * MICROPHONE_FRAME_SIZE
                    if legacy:
                        await asyncio.wait_for(ws.send_bytes(b"\x01"), VOICE_WRITE_TIMEOUT)
                    if not legacy or received == 1:
                        receipt = b"\x02" + received.to_bytes(4, "big")
                        await asyncio.wait_for(ws.send_bytes(receipt), VOICE_WRITE_TIMEOUT)
                    acknowledge_at = now + 0.5
        except asyncio.TimeoutError:
            if not ws.prepared:
                raise web.HTTPServiceUnavailable() from None
            logging.warning("Session microphone input or delivery stalled")
        except (OSError, RuntimeError):
            if not ws.prepared:
                raise web.HTTPServiceUnavailable() from None
        finally:
            await self.finish_voice("microphone_task", ws, playback)
        return ws

    async def stop(self):
        streams = [task for task in (self.audio_task, self.microphone_task) if task is not None]
        for task in streams:
            if task not in self.retiring:
                task.cancel()
        await asyncio.gather(*streams, return_exceptions=True)
        await asyncio.gather(*self.retiring, return_exceptions=True)
        for process in (self.clipboard, self.sound, self.bus):
            await stop_process(process)
