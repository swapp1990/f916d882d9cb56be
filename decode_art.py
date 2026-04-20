"""Pull the hidden ASCII-art comments from the iframe srcdoc in the bundle."""
import urllib.request, gzip, re, sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

r = urllib.request.urlopen(urllib.request.Request(
    "https://puzzle.neonhealth.com/assets/index-DHgyUH6D.js",
    headers={"User-Agent":"curl","Accept-Encoding":"gzip"}), timeout=20)
data = r.read()
if r.headers.get("Content-Encoding") == "gzip":
    data = gzip.decompress(data)
body = data.decode("utf-8", errors="replace")

start = body.find("<!DOCTYPE html>")
end = body.find("</html>", start) + len("</html>")
srcdoc = body[start:end]
print(f"srcdoc span: {start}..{end}, len={end-start}")

# Print any comment lines that contain block-drawing characters
blocks = "\u2580\u2584\u2588\u258c\u2590\u2596\u2597\u2598\u2599\u259a\u259b\u259c\u259d\u259e\u259f"
for line in srcdoc.splitlines():
    if line.lstrip().startswith("//") and any(c in line for c in blocks):
        print(line)
