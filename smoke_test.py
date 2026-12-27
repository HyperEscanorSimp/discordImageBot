
import asyncio, io, os, tempfile
from pathlib import Path
from PIL import Image
import bot

async def main():
    # images
    imgs = [u async for u in bot.image_candidates("mountain lake", 30)]
    ok = 0; samples = []
    for u in imgs[:12]:
        try:
            data, ct, _ = await bot.safe_fetch(u)
            info = bot.inspect_image(data)
            if info:
                ok += 1
                if len(samples) < 3: samples.append((u[:80], info["format"], info["width"], info["height"], len(data)))
        except Exception as e:
            pass
    print(f"IMAGES: {len(imgs)} candidates, {ok}/12 downloaded as valid images")
    for s in samples: print("   ", s)

    gifs = [u async for u in bot.gif_candidates("cute cat", 30)]
    gok = 0; anim = 0; gs = []
    for u in gifs[:12]:
        try:
            data, ct, _ = await bot.safe_fetch(u)
            info = bot.inspect_image(data)
            if info and info["format"] == "GIF":
                gok += 1
                if info["frames"] > 1: anim += 1
                if len(gs) < 3: gs.append((u[:80], info["width"], info["height"], info["frames"], len(data)))
        except Exception:
            pass
    print(f"GIFS: {len(gifs)} candidates, {gok}/12 valid GIF files, {anim} animated")
    for s in gs: print("   ", s)

    png = await bot.screenshot_page("https://example.com", False)
    im = Image.open(io.BytesIO(png)); print("SCREENSHOT viewport:", im.format, im.size, len(png), "bytes")
    Path("/tmp/smoke_example.png").write_bytes(png)
    png2 = await bot.screenshot_page("https://example.com", True)
    im2 = Image.open(io.BytesIO(png2)); print("SCREENSHOT full_page:", im2.format, im2.size, len(png2), "bytes")
    try:
        await bot.screenshot_page("http://127.0.0.1:8791/", False)
        print("SCREENSHOT SSRF: localhost NOT blocked (bad)")
    except bot.UnsafeURL as e:
        print("SCREENSHOT SSRF: localhost blocked:", e)

    frame, why = await bot.youtube_frame("https://www.youtube.com/watch?v=dQw4w9WgXcQ", 83)
    if frame:
        fi = Image.open(io.BytesIO(frame)); print("YOUTUBE FRAME @1:23:", fi.format, fi.size, len(frame))
    else:
        print("YOUTUBE FRAME failed:", why)
    thumbs = []
    for name in ("maxresdefault", "hqdefault"):
        try:
            d, _, _ = await bot.safe_fetch(f"https://i.ytimg.com/vi/dQw4w9WgXcQ/{name}.jpg")
            thumbs.append((name, bot.inspect_image(d)["width"]))
        except Exception as e:
            thumbs.append((name, str(e)))
    print("YOUTUBE THUMBS:", thumbs)

    # dedupe
    tmp = tempfile.mktemp(suffix=".db")
    d = bot.PostedDB(Path(tmp))
    url = "https://cdn.discordapp.com/attachments/1/2/pic.png?ex=abc&is=def&hm=123"
    n = bot.normalize_url(url)
    sha = bot.sha256_bytes(b"same-image-bytes")
    d.add("chanA", n, sha)
    print("DEDUPE same channel, same URL (different signature params):", d.has_url("chanA", bot.normalize_url("https://cdn.discordapp.com/attachments/1/2/pic.png?ex=zzz")))
    print("DEDUPE same channel, same sha256 from different URL:", d.has_sha("chanA", bot.sha256_bytes(b"same-image-bytes")))
    print("DEDUPE different channel, same URL allowed:", not d.has_url("chanB", n))
    print("DEDUPE different channel, same sha allowed:", not d.has_sha("chanB", sha))
    os.unlink(tmp)
    if bot._session: await bot._session.close()

asyncio.run(main())
