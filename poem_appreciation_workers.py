import json, os, subprocess, sys, time
from concurrent.futures import ThreadPoolExecutor, as_completed

prompt = """你是“诗词赏析小弟”，负责独立赏析下面这首打油诗/恶搞词。请从格律与体裁、意象与典故、语言风格、情感主题、幽默/讽刺效果、可改进之处六个方面输出中文赏析，约500-700字；不要调用工具，不要提及其他小弟或系统。

滚滚湘江北逝水，雨花淘尽英雄。 是非成败转头空，电车疯狂卖，几度待业中。 青丝废材家中躺，惯做白日长梦。 一壶可乐笑群雄，古今多少事，都附向量中。"""

def worker(i):
    start=time.time()
    try:
        p=subprocess.run([sys.executable,"-m","agent.cli","--no-mcp","--max-turns","1",prompt],capture_output=True,text=True,cwd=os.getcwd(),timeout=240)
        out=p.stdout.strip() or p.stderr.strip()
        return i,out[:4000],round(time.time()-start,1),p.returncode
    except Exception as e:
        return i,str(e)[:4000],round(time.time()-start,1),None

with ThreadPoolExecutor(max_workers=3) as ex:
    futs=[ex.submit(worker,i+1) for i in range(3)]
    results=[]
    for f in as_completed(futs):
        results.append(f.result())
results.sort(key=lambda x:x[0])
for i,out,secs,rc in results:
    print(f"=== 小弟{i} rc={rc} {secs}s ===")
    print(out)
    print()
