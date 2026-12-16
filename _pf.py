import sys, time
sys.path.insert(0, '.')
from ffbatch.ui import App
from ffbatch import resolver as rf
import ffbatch.ui as U

app = App()
app.update()
app.dest_var.get()

links = [rf.Link(url=f"https://fuckingfast.co/abc{i}#G.part{i:02d}.rar", file_id=f"abc{i}",
                 label=f"G.part{i:02d}.rar", group="G") for i in range(3)]
app.insert_links(links)
app.update()

# answer the "Start anyway?" dialog automatically
asked = {}
def fake_yes(*a, **k):
    asked['msg'] = a[1] if len(a) > 1 else ''
    return False          # decline, so we stay in the failed branch
U.messagebox.askyesno = fake_yes

app.start()
for _ in range(120):
    app.update()
    if not app.busy and asked:
        break
    time.sleep(0.1)

print("DIALOG:", asked.get('msg', 'NONE').replace("\n", " ")[:200])
print("STATUS:", app.status_var.get())
app.destroy()
