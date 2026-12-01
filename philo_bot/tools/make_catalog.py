"""Writes the prompts of catalog personas that have none yet into catalog.json: python tools/make_catalog.py [id ...]

Picking somebody from the menu then takes no waiting. Costs about 8 thousand tokens a persona; three at a time,
so that the chats on the same Gonka account still get through.
"""
import asyncio, os, sys, time
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
for line in (ROOT / ".env").read_text().splitlines():
    if "=" in line and not line.lstrip().startswith("#"):
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip("'\""))
import gonka
import personas as P

AT_ONCE = int(os.environ.get("AT_ONCE", "3"))
PAUSES = (30, 60, 120, 240, 300, 300, 300, 300, 300, 300)   # Gonka is sometimes down for a quarter of an hour


async def write(pid: str, gate: asyncio.Semaphore) -> None:
    meta = P.CATALOG[pid]
    messages = [{"role": "system", "content": P.PERSONA_MAKER.format(example=P.KANT)},
                {"role": "user", "content": f"Кого добавить: {meta['full']}"}]
    started = time.monotonic()
    for pause in (*PAUSES, None):
        async with gate:
            try:
                prompt = await gonka.ask(messages, lambda text: P.check_prompt((P.parse_persona(text) or {}).get("prompt", "")),
                                         max_tokens=8000, timeout=240)
                break
            except gonka.GonkaError as e:
                print(f"✗ {pid}: {str(e)[:120]}", flush=True)
        if pause is None:
            return
        await asyncio.sleep(pause)
        messages[1]["content"] += " "          # the router caches identical requests
    P.save_written(pid, prompt)
    print(f"✓ {pid}: {len(prompt)} chars, {time.monotonic() - started:.0f} s", flush=True)


async def main() -> None:
    P.refresh()
    todo = sys.argv[1:] or [pid for pid in P.CATALOG if pid not in P.BUILTIN]
    print(f"{len(todo)} to write: {' '.join(todo)}", flush=True)
    gate = asyncio.Semaphore(AT_ONCE)
    await asyncio.gather(*(write(pid, gate) for pid in todo))
    await gonka.http.aclose()
    P.refresh()
    print("missing:", [pid for pid in P.CATALOG if pid not in P.BUILTIN], flush=True)

asyncio.run(main())
