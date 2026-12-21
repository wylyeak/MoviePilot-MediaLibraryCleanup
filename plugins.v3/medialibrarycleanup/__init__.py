"""MoviePilot V3 local plugin for hard-linked media libraries."""
import json
import re
import subprocess
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
from apscheduler.triggers.cron import CronTrigger
from app.sdk.plugin import _PluginBase
from app.sdk.logging import logger
from app.schemas.types import MessageType

DATA = Path("/config/media-library-cleanup")
ZONE = ZoneInfo("Asia/Shanghai")

DEFAULTS = {
    "enabled": False,
    "preview": True,
    "cron": "11 4 * * *",
    "exclude": "",
    "videos": True,
    "nfo": True,
    "images": True,
    "subtitles": False,
    "empty": True,
    "limit": 60,
    "drop": 20,
    "grace": 0,
    "notify_clean": True,
    "notify_error": True,
    "notify_ok": False,
    "details": True,
    "days": 90
}

class MediaLibraryCleanup(_PluginBase):
    plugin_name = "媒体库清理"
    plugin_desc = "适合通过 NFS 挂载 NAS 的 MoviePilot。定时核对硬链接，确认下载源文件已删除后，清理媒体库中对应的影片。无需监听远端删除事件或连接下载器，下载目录只读。"
    plugin_icon = "clean.png"
    plugin_version = "3.3.3"
    plugin_author = "wylyeak"
    author_url = "https://github.com/wylyeak"
    plugin_config_prefix = "medialibrarycleanup_"
    plugin_order = 55
    auth_level = 2
    _enabled = False
    _preview = True
    _cron = "11 4 * * *"

    def init_plugin(self, config=None):
        cfg = dict(DEFAULTS, **(config or {}))
        self.cfg = cfg
        self._enabled = cfg.get("enabled") is True
        self._preview = cfg.get("preview") is not False
        self._cron = cfg.get("cron") or "11 4 * * *"

    @staticmethod
    def pairs(rows, types, normalize):
        result = {}
        if not isinstance(rows, list):
            raise ValueError("目录配置无效")
        for item in rows:
            if item.transfer_type != "link":
                continue
            if item.storage != "local" or item.library_storage != "local":
                continue
            pair = (item.download_path, item.library_path)
            if any(not x or not Path(x).is_absolute() or x.startswith("//") or any(c in x for c in "\r\n|") or ".." in Path(x).parts for x in pair):
                raise ValueError("本地硬链接目录不完整")
            src, lib = map(Path,pair)
            if (len(src.parts)<2 or len(lib.parts)<2 or
                    src.is_relative_to(lib) or lib.is_relative_to(src)):
                raise ValueError("下载与媒体库目录冲突")
            if item.library_type_folder is not True:
                raise ValueError("未开启媒体类型子目录")
            selected = types
            if item.media_type:
                fixed = normalize(item.media_type) or item.media_type
                if fixed not in types:
                    raise ValueError("无法确认影视类型")
                selected = [fixed]
            result.setdefault((str(src),str(lib)),set()).update(selected)
        if not result:
            raise ValueError("未找到有效的硬链接目录")
        return [{"source":x,"library":y,"categories":[t for t in types if t in result[x,y]]}
                for x,y in sorted(result)]

    def system_pairs(self):
        from app.schemas.system import TransferDirectoryConf
        from app.schemas.types import SystemConfigKey, MediaType
        from app.application.classification.reference import classification_media_type
        rows = self.systemconfig.get(SystemConfigKey.Directories)
        if not isinstance(rows,list):
            raise ValueError("无法读取系统目录")
        return self.pairs([TransferDirectoryConf.model_validate(x) for x in rows],
                          (MediaType.MOVIE.value,MediaType.TV.value),classification_media_type)

    def get_state(self):
        return self._enabled

    def get_api(self):
        from fastapi import Depends
        from app.api.dependencies.auth import get_current_active_superuser
        return [dict(path="/"+name, endpoint=func, methods=["POST"], auth="bear",
                     dependencies=[Depends(get_current_active_superuser)],summary=label)
                for name,func,label in (("preview",self.manual_preview,"立即预览"),
                                         ("run",self.manual_run,"按已保存设置执行"))]

    def manual_preview(self):
        return self.run(force_preview=True)

    def manual_run(self):
        if not self._enabled:
            return dict(success=False,message="请先启用并保存插件")
        return self.run()

    def stop_service(self):
        self._enabled = False

    def get_service(self):
        if not self._enabled:
            return []
        return [{"id":"MediaLibraryCleanup","name":"媒体库清理",
                 "trigger":CronTrigger.from_crontab(self._cron, timezone=ZONE),
                 "func":self.run}]

    @staticmethod
    def describe(paths):
        groups = {}
        other = []
        for path in paths:
            p = Path(path)
            match = re.search(r"(?i)\bS(\d+)E(\d+)(?!\d|[- ]?E?\d+)", p.stem)
            if match and len(p.parts)>3:
                name = p.parent.parent.name if re.fullmatch(r"(?i)Season \d+",p.parent.name) else p.parent.name
                season, episode = map(int, match.groups())
                groups.setdefault((name,season), set()).add(episode)
            else:
                other.append(p.stem)
        lines = []
        for (name,season), episodes in sorted(groups.items()):
            spans = []
            for n in sorted(episodes):
                if spans and n == spans[-1][1]+1:
                    spans[-1][1] = n
                else:
                    spans.append([n,n])
            ranges = "、".join(f"E{a:02}" if a==b else f"E{a:02}–E{b:02}" for a,b in spans)
            lines.append(f"《{name}》S{season:02} {ranges}")
        return lines + sorted(other)

    @staticmethod
    def report(result):
        preview = result["preview"]
        lines = result.get("output", "").splitlines()
        stamp = datetime.fromisoformat(result["finished"]).strftime("%m-%d %H:%M 北京时间")
        counts = re.fullmatch(r"媒体库视频 (\d+) 源文件存在 (\d+) 源文件消失 (\d+) 待核实 (\d+)", lines[0] if lines else "")
        confirmed = [x[4:] for x in lines if x.startswith("已删除 ")]
        held = [x[3:] for x in lines if x.startswith("保留 ")]
        candidates = [x[3:] for x in lines if x.startswith("候选 ")]
        deferred = [x[3:] for x in lines if x.startswith("暂缓 ")]
        total,present,missing,unknown = map(int,counts.groups()) if counts else (0,0,0,0)
        failed = not result["success"] or not counts or (not preview and len(confirmed)+len(deferred)!=missing)
        if not failed and total==present and not unknown and not missing and all(x.startswith("目录基线初始化") for x in lines[1:]):
            return None
        title = "媒体库清理完成" if confirmed else "媒体库清理异常"
        body = [stamp]
        if failed:
            title = "媒体库清理失败"
            if result.get("error")=="系统目录异常":
                body.append("无法确认本地硬链接配对，已停止。请检查 MoviePilot 系统目录。")
            elif any(t in result.get("error","") for t in ("挂载","设备号","目录身份","缺少可验证")):
                body.append("存储卷或目录身份核验失败，已停止。请检查挂载。")
            body.append("请检查插件日志及删除清单。")
        if confirmed:
            moved = next((x.split() for x in lines if x.startswith("删除合计 ")), [])
            extra = f"、{moved[3]} 个附属文件" if len(moved)>=5 else ""
            body.append(f"已永久删除 {len(confirmed)} 个视频" + extra)
            body.extend(MediaLibraryCleanup.describe(confirmed))
        if preview:
            title += "（预览）"
            if candidates:
                body.append("预计清理，未删除")
                body.extend(MediaLibraryCleanup.describe(candidates))
        if deferred:
            body.append(f"暂缓清理 {len(deferred)} 项")
            body.extend(MediaLibraryCleanup.describe(deferred[:15]))
        if unknown:
            body.append(f"保留待核实 {unknown} 项" + ("（仅列前 15 项）" if unknown>15 else ""))
            body.extend(MediaLibraryCleanup.describe(held))
        return title, "\n".join(body)

    def run(self, force_preview=False):
        if not self._enabled and not force_preview:
            return
        cfg = self.cfg.copy()
        preview = force_preview or self._preview
        result = self.execute(cfg,preview)
        if not result["success"] and not force_preview:
            raise RuntimeError("源文件核对失败，详见插件历史")
        summary = result.get("output","").split("\n")[0] or "请检查日志"
        return {"success":result["success"],"message":summary+"，详情见插件页面"}

    def execute(self,cfg,preview):
        now = datetime.now(ZONE)
        result = dict(started=now.isoformat(), preview=preview, success=False)
        report_identity = None
        try:
            if not str(cfg["days"]).isdigit() or not 1<=int(cfg["days"])<=3650:
                raise ValueError("历史天数无效")
            try:
                cfg["mappings"] = self.system_pairs()
            except Exception as exc:
                raise RuntimeError("系统目录异常") from exc
            proc = subprocess.run(["/opt/venv/bin/python3","-IB",str(Path(__file__).with_name("cleanup.py")),
                                   "--preview" if preview else "--apply"],
                                  input=json.dumps(cfg), capture_output=True, text=True, timeout=300, check=False)
            report_identity = next((line for line in proc.stderr.splitlines()
                                    if line.startswith("STATE_READY ")), None)
            result.update(success=proc.returncode==0 and bool(proc.stdout.strip()), output=proc.stdout.strip())
            if proc.returncode:
                result["error"] = (proc.stderr.strip().splitlines() or ["执行失败"])[-1][:400]
        except subprocess.TimeoutExpired as exc:
            result["output"] = (exc.stdout or b"").decode(errors="replace")
            result["error"] = "TimeoutExpired"
        except Exception as exc:
            result["error"] = "系统目录异常" if str(exc)=="系统目录异常" else type(exc).__name__
        result["finished"] = datetime.now(ZONE).isoformat()
        tmp = DATA / (now.strftime("%Y%m%d-%H%M%S-%f")+".tmp")
        try:
            st=DATA.stat()
            if (report_identity!=f"STATE_READY {st.st_dev}:{st.st_ino}" or
                    DATA.resolve(strict=True)!=DATA or st.st_dev!=DATA.parent.stat().st_dev):
                raise OSError("报告目录异常")
            with tmp.open("x") as f:
                json.dump(result,f,ensure_ascii=False)
            tmp.replace(DATA/"latest.json")
            with tmp.open("x") as f:
                json.dump(result,f,ensure_ascii=False)
            tmp.replace(DATA/("history-"+tmp.stem+".json"))
            cutoff = now.timestamp()-int(cfg["days"])*86400
            for file in DATA.iterdir():
                if re.fullmatch(r"history-\d{8}-\d{6}-\d{6}\.json|delete-\d{8}-\d{6}-[a-f0-9]{8}\.jsonl",file.name):
                    st=file.lstat()
                    if not file.is_symlink() and st.st_nlink==1 and file.is_file() and st.st_mtime<cutoff:
                        file.unlink()
        except (OSError,ValueError,TypeError):
            result["success"] = False
            logger.error("状态目录未通过校验或报告写入失败")
        notice = self.report(result)
        output = result.get("output","")
        cleaned = "\n已删除 " in output
        anomaly = (not result["success"] or "待核实 0" not in output.split("\n")[0]
                   or "\n暂缓 " in output or (preview and "\n候选 " in output)
                   or (notice is not None and not cleaned))
        if notice is None and cfg["notify_ok"]:
            notice = ("媒体库清理正常",output.splitlines()[0])
        if notice is not None and ((cleaned and cfg["notify_clean"]) or
                (anomaly and cfg["notify_error"]) or (not cleaned and not anomaly and cfg["notify_ok"])):
            title, text = notice
            if not cfg["details"]:
                text = "\n".join(x for x in text.splitlines() if x.startswith(("已永久删除","保留待核实","请检查","暂缓清理","预计清理","媒体库视频")) or "北京时间" in x)
            parts = [""]
            for line in text.splitlines():
                if len((parts[-1]+line).encode()) > 1700:
                    parts.append("")
                parts[-1] += line + "\n"
            for i,part in enumerate(parts,1):
                suffix = f" ({i}/{len(parts)})" if len(parts)>1 else ""
                self.post_message(mtype=MessageType.MediaServer, title=title+suffix, text=part.strip())
        if not result["success"]:
            logger.error("媒体库清理失败，请检查 latest.json 和本次删除清单")
            return result
        logger.info("媒体库清理 " + result["output"].splitlines()[0])

        return result

    @staticmethod
    def buttons():
        return [{"component":"VBtn","text":label,"props":{"variant":"tonal","class":"ma-1","color":color},
                 "events":{"click":{"api":"plugin/MediaLibraryCleanup/"+name,"method":"post"}}}
                for label,name,color in [("立即预览","preview","primary"),("按已保存设置执行","run","warning")]]

    def get_form(self):
        def node(component, text="", content=None, **props):
            out = {"component":component, "props":props}
            if content is not None:
                out["content"] = content
            if text:
                out["text"] = text
            return out

        def note(text):
            return node("div", text, **{"class":"text-body-2 text-medium-emphasis my-2"})

        def col(child, size=6):
            return node("VCol", content=[child], cols=12, sm=size)

        def row(*items):
            return node("VRow", content=list(items), dense=True, align="center", **{"class":"my-2"})

        def field(key, label, kind="VTextField", **props):
            return node(kind, model=key, label=label, density="compact", hideDetails="auto", **props)

        def switch(key, label):
            return field(key,label,"VSwitch",color="primary")

        def number(key, label, lo, hi):
            return col(field(key,label,type="number",min=lo,max=hi))

        def group(title, *items):
            return node("VExpansionPanel", content=[
                node("VExpansionPanelTitle",title,**{"class":"font-weight-medium"}),
                node("VExpansionPanelText",content=list(items))])

        def button(preview):
            path = "preview" if preview else "run"
            confirm = "" if preview else (
                "if(!window.confirm('按已保存的配置运行。若已关闭仅预览，将永久删除符合条件的视频和关联文件，无法撤销。继续吗？')) return; ")
            action = ("function(e){ e.preventDefault(); " + confirm +
                      "const el=e.currentTarget; if(el.disabled)return; el.disabled=true; "
                      "window.MoviePilotAPI.post('plugin/MediaLibraryCleanup/"+path+"',{})"
                      ".then(r=>{const v=r?.data??r; window.alert(v?.message||r?.message||'请到插件详情查看运行记录')})"
                      ".catch(()=>window.alert('运行失败，请检查插件日志')).finally(()=>{el.disabled=false}) }")
            return node("VBtn","立即预览" if preview else "确认后执行",type="button",onClick=action,
                        color="primary" if preview else "error",variant="tonal",
                        prependIcon="mdi-eye-outline" if preview else "mdi-play-outline")

        directories=[]
        try:
            for pair in self.system_pairs():
                directories.append(node("VSheet",rounded="lg",border=True,**{"class":"px-3 mb-2"},content=[
                    row(*[col(node("div",content=[
                        node("div",label,**{"class":"text-caption text-medium-emphasis"}),
                        node("div",pair[key],style="overflow-wrap:anywhere;font-family:monospace;font-size:14px")
                    ])) for key,label in (("source","下载目录 · 只读"),("library","媒体库"))]),
                    node("div","一级分类 · " + "、".join(pair["categories"]),**{"class":"text-body-2 pb-2 text-medium-emphasis"})
                ]))
        except Exception:
            directories.append(node("VAlert",type="error",text="无法确认目录或分类，已停止清理。请检查本地硬链接规则和媒体库类型子目录设置。"))
        settings = [
            row(col(switch("enabled","启用定时核对"),4),col(switch("preview","仅预览"),3),
                col(field("cron","Cron（北京时间）"),5)),
            note("通过 NFS 挂载 NAS 时，插件定时核对硬链接，无需监听远端删除事件。只删下载任务、保留源文件时不会清理。按天清理请选「定时清理媒体库」，从媒体服务器删片并同步删源请选「媒体文件同步删除」。"),
            node("VAlert",type="warning",variant="tonal",density="compact",
                 text="关闭「仅预览」后，清理将永久删除媒体库文件。下载目录只读。"),
            node("div","系统目录",**{"class":"text-subtitle-1 font-weight-bold mt-4"}),
            note("自动同步 MoviePilot 的本地硬链接规则。请在系统目录中调整配对。"),
            *directories,
            field("exclude","排除路径（每行一条）","VTextarea",rows=1,autoGrow=True),
            node("div",content=[button(True),note("仅核对已保存的配置。")],
                 **{"class":"d-flex flex-wrap align-center gap-3 my-3"}),
            node("VExpansionPanels",multiple=True,variant="accordion",content=[
                group("清理范围",
                      switch("videos","清理失去来源的视频"),
                      note("关闭视频清理时，关联文件与空目录也会保留。"),
                      row(col(switch("nfo","NFO 和 .plexmatch")),col(switch("images","海报和剧照")),
                          col(switch("subtitles","同名外挂字幕")),col(switch("empty","本次腾空的目录")))),
                group("安全阈值与宽限期",
                      row(number("limit","单次上限（个）",1,500),number("drop","数量降幅上限（%）",1,99),
                          number("grace","宽限期（小时）",0,8760),number("days","历史保留（天）",1,3650)),
                      note("超过任一上限会整批暂停。宽限期从首次正式核对发现源文件消失时起算，0 表示不等待。")),
                group("通知与剧集明细",
                      row(col(switch("notify_clean","清理成功")),col(switch("notify_error","异常或待核实")),
                          col(switch("notify_ok","正常无变化")),col(switch("details","附带剧集明细"))),
                      note("使用 MoviePilot 的媒体服务器通知渠道。")),
                group("手动执行与目录规则",
                      note("自动识别挂载点。同卷可配置多组硬链接规则，下载目录和媒体库不能重叠。修改映射、分类或排除项后，首次正式运行只建立基线。"),
                      note("此操作使用已保存的配置。请先保存并预览，核对待清理清单。"),
                      button(False))
            ])
        ]
        return [node("VForm",content=settings)], DEFAULTS.copy()


    def get_page(self):
        items=self.buttons()
        items.append({"component":"VAlert","props":{"text":"在 NAS 上删除下载源文件后，插件会在下次核对时检查对应的媒体库硬链接。无需连接下载器。只删任务、保留文件时不清理。手动操作使用已保存设置，正式清理会永久删除。","type":"info"}})
        panels=[]
        files=sorted(DATA.glob("history-*.json"),reverse=True)
        if not files and (DATA/"latest.json").is_file():
            files=[DATA/"latest.json"]
        for file in files:
            if file.is_symlink() or file.resolve().parent!=DATA:
                continue
            try:
                row=json.loads(file.read_text())
                lines=row.get("output","").splitlines()
                label=row["finished"][:19].replace("T"," ") + (" 预览" if row["preview"] else " 正式")
                label+=" · "+("完成" if row["success"] else "失败")
                if lines: label+=" · "+lines[0]
                info=lines[1:]
                if row.get("error"): info.append(row["error"])
                panels.append({"component":"VExpansionPanel","content":[
                    {"component":"VExpansionPanelTitle","text":label},
                    {"component":"VExpansionPanelText","content":[{"component":"VListItem","props":{"title":line}} for line in info or ["无变动"]]}]})
            except (OSError,ValueError,KeyError):
                continue
        if panels: items.append({"component":"VExpansionPanels","content":panels})
        else: items.append({"component":"VAlert","props":{"text":"尚无核对记录"}})
        return items
