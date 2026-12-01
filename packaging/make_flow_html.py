"""Build web/flow.html from batch.html's head (styles + icons) and flow_body.html, so both apps look the same."""
from pathlib import Path

web = Path(__file__).resolve().parent.parent / "flow_automator" / "web"
batch = (web / "batch.html").read_text(encoding="utf-8")
body = (web / "flow_body.html").read_text(encoding="utf-8")
head_end = batch.index('<div class="app">')                 # styles, icon symbols and <body>
head = batch[:head_end].replace("<title>Veo Mark Remover</title>", "<title>Flow Studio</title>")
body = body.split("-->", 1)[1] if body.startswith("<!--") else body
(web / "flow.html").write_text(head + body, encoding="utf-8")
print("wrote", web / "flow.html")
