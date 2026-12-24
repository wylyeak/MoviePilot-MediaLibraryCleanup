"""Verify hard links and clean only confirmed library entries."""
import hashlib
import datetime, fcntl, json, os, re, stat, sys, uuid
from pathlib import Path


home = Path('/config/media-library-cleanup')
state = home/'owners.json'
import time, errno
video = '.mp4 .mkv .avi .ts .mov .m4v .m2ts .wmv .rmvb .webm'.split()
sub = {'.srt','.ass','.ssa','.vtt','.sup','.sub','.idx'}
def check(ok, why):
    if not ok:
        raise RuntimeError(why)

def configure(cfg):
    global source_for, cats, skips, opt, meta
    opt=dict(cfg)
    for key,lo,hi in [('limit',0,500),('drop',0,99),('grace',0,8760),('days',1,3650)]:
        raw=cfg.get(key)
        check(type(raw) in (int,str) and re.fullmatch(r'[0-9]+',str(raw)) and
              lo<=int(raw)<=hi and (key not in ('limit','drop') or int(raw)>0 or str(raw)=='0'),
              '数值设置无效 '+key)
        opt[key]=int(cfg[key])
    for k in ('videos','nfo','images','empty','subtitles'):
        check(type(opt[k]) is bool,'开关无效 '+k)
    meta=set()
    if opt['nfo']: meta.add('.nfo')
    if opt['images']: meta.update(['.jpg','.jpeg','.webp','.png'])
    if opt['subtitles']: meta.update(sub)
    cats={}
    source_for={}
    check(isinstance(cfg.get("mappings"),list),"系统目录无效")
    for pair in cfg["mappings"]:
        check(isinstance(pair,dict) and set(pair)=={"source","library","categories"} and
              all(isinstance(v,str) and v and not any(c in v for c in "\r\n|") for v in (pair["source"],pair["library"])),"目录配对无效")
        src,lib=Path(pair["source"]),Path(pair["library"])
        for path in (src,lib):
            check(path.anchor=='/' and len(path.parts)>1 and
                  not any(t.startswith('.') or t=='pic' for t in path.parts),'路径受保护或非绝对路径')
        check(lib not in source_for,'媒体库重复映射')
        source_for[lib]=src
        values=pair["categories"]
        check(isinstance(values,list) and values and all(v in ("电影","电视剧") for v in values)
              and len(set(values))==len(values),"系统影视分类无效")
        cats[lib]=values
    check(source_for,'未配置映射')
    skips=[Path(x.strip()) for x in (cfg.get('exclude') or '').splitlines() if x.strip()]
    for p in skips:
        check('..' not in p.parts and any(p.is_relative_to(d) for d in [*source_for,*source_for.values()]),'排除路径必须位于已配置目录内')

def excluded(p):
    return any(p.is_relative_to(x) for x in skips)

def mount_table():
    def decode(s):
        return re.sub(r'\\([0-7]{3})', lambda m:chr(int(m[1],8)),s)
    table={}
    for line in Path('/proc/self/mountinfo').read_text().splitlines():
        left,right=line.split(' - ',1)
        fields=left.split()
        point=Path(decode(fields[4]))
        fs,source=right.split()[:2]
        table.setdefault(point,[]).append((fs,decode(source),decode(fields[3]),fields[2]))
    return table

def mount_for(path,table):
    for point in (path,*path.parents):
        if point in table:
            check(len(table[point])==1,'重复挂载')
            return point
    raise RuntimeError('挂载缺失')

def overlaps(a,b):
    return a.is_relative_to(b) or b.is_relative_to(a)

def mounts():
    table=mount_table()
    volumes={}
    locations=[]
    def register(path,role):
        point=mount_for(path,table)
        fs,source,subpath,dev=table[point][0]
        backing=Path(subpath)/path.relative_to(point)
        check(not any(p!=path and p.is_relative_to(path) for p in table),'存在嵌套挂载')
        check(path.resolve()==path,'路径含符号链接')
        check('pic' not in backing.parts and 'pic' not in Path(source).parts,'路径受保护')
        if role=='state':
            check(point!=path and path.parent.is_dir(),'状态目录挂载异常')
            st=path.parent.stat()
            check(not path.exists() or (path.is_dir() and path.stat().st_dev==st.st_dev),'状态目录异常')
        else:
            check(point!=Path('/') and fs in ('nfs','nfs4','ext4','xfs','btrfs','zfs')
                  and source not in ('','none','-'),'挂载缺失或类型不支持')
            check(path.is_dir(),'媒体路径异常')
            st=path.stat()
            info=[fs,source,subpath,point.stat().st_ino]
            entry=volumes.setdefault(str(point),{'volume':info,'paths':{}})
            entry['paths'][str(path)]=st.st_ino
        check(dev==f'{os.major(st.st_dev)}:{os.minor(st.st_dev)}','设备号与挂载不符')
        for other,kind,device,real,origin in locations:
            if role==kind=='source' and path==other:
                continue
            check(not overlaps(path,other) and not ((dev==device or (fs,source)==origin) and overlaps(backing,real)),
                  '目录重叠或挂载别名冲突')
        locations.append((path,role,dev,backing,(fs,source)))
        return point,dev

    register(home,'state')
    for lib,src in source_for.items():
        _,srcdev=register(src,'source')
        point,dev=register(lib,'library')
        check(srcdev==dev,'配对目录必须在同一文件系统')
        for cat in cats[lib]:
            path=lib/cat
            check(path.is_dir() and path.resolve(strict=True)==path and
                  path.stat().st_dev==lib.stat().st_dev,'媒体分类路径异常')
            volumes[str(point)]['paths'][str(path)]=path.stat().st_ino
    return volumes

def validate_pins(old,current):
    check(isinstance(old,dict),'挂载基线异常')
    previous_roots={p:r for r,v in old.items() for p in v['paths']}
    for root,item in current.items():
        check(all(previous_roots.get(p,root)==root for p in item['paths']),'目录挂载点变化')
        if root not in old: continue
        ref=old[root]
        check(ref['volume']==item['volume'],'挂载身份变化')
        for path,ino in item['paths'].items():
            check(ref['paths'].get(path,ino)==ino,'目录身份变化')

def missing(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    return False

def identity(p):
    st=p.lstat()
    check(stat.S_ISREG(st.st_mode) and p.resolve()==p,'文件类型异常')
    return [st.st_ino,st.st_size,st.st_mtime_ns]

def inventory():
    sources={}
    def fail(e): raise e
    for src in sorted(set(source_for.values())):
        for parent,dirs,names in os.walk(src,onerror=fail):
            dirs[:]=sorted(d for d in dirs if d not in ('@eaDir','#recycle','.snapshot','@Recycle'))
            for n in sorted(names):
                p=Path(parent)/n
                st=p.lstat()
                if stat.S_ISREG(st.st_mode) and st.st_nlink>1:
                    sources.setdefault((src,st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns),[]).append(str(p))
    current={}
    def error(e): raise e
    for r in source_for:
        for cat in cats[r]:
            for parent,dirs,names in os.walk(r/cat,onerror=error):
                dirs[:]=[d for d in dirs if d not in ('@eaDir','#recycle','.snapshot')]
                for n in names:
                    p=Path(parent)/n
                    if p.suffix.lower() not in video: continue
                    stamp=identity(p)
                    current[str(p)]=[stamp,sources.get((source_for[r],p.stat().st_dev,*stamp),[])]
    return current

def plan(old,current):
    move={}; known={}; unknown=[]
    for p,(stamp,owners) in current.items():
        if owners:
            known[p]=[stamp,owners]
        elif p in old and old[p][0]==stamp and old[p][1]:
            known[p]=old[p]
            if not excluded(Path(p)) and not any(excluded(Path(x)) for x in old[p][1]) and Path(p).lstat().st_nlink==1 and all(missing(Path(src)) for src in old[p][1]):
                move[Path(p)]=stamp
            else:
                unknown.append(p)
        else: unknown.append(p)
    return known,move,unknown

def descendants(folder):
    """共享海报判定不能忽略不可读的子目录。"""
    def fail(error):
        raise error
    for parent,dirs,names in os.walk(folder,onerror=fail,followlinks=False):
        for name in dirs+names:
            yield Path(parent)/name

def shared_art(p):
    """通用海报和剧集元数据只走整组检查，防止与视频同名时绕过保护。"""
    return p.name=='.plexmatch' or re.fullmatch(
        r'tvshow|movie|season|poster|folder|logo|clearlogo|banner|backdrop|fanart\d*|season\d+-poster',p.stem,re.I)

def sidecars(move):
    extra={}
    for folder in {p.parent for p in move}:
        group=[p for p in move if p.parent==folder]
        others={x.stem for x in folder.iterdir() if x.suffix.lower() in video and x not in move}
        group=[p for p in group if p.stem not in others]
        for x in folder.iterdir():
            if excluded(x) or shared_art(x): continue
            if opt['subtitles'] and x.suffix.lower() in sub and any(re.fullmatch(re.escape(p.stem)+r'(?:\.[\w-]+)*',x.stem) for p in group):
                extra[x]=identity(x)
            if x.suffix.lower() in meta and any(x.stem in (p.stem,p.stem+'-thumb',p.stem+'-poster',p.stem+'-fanart') for p in group):
                extra[x]=identity(x)
    # Shared artwork only when the last video in this exact season/show leaves.
    groups=set()
    for p in move:
        folder=p.parent
        if re.fullmatch(r'Season \d+',folder.name):
            groups.add(folder)
            groups.add(folder.parent)
        elif folder.name.endswith(')'):
            groups.add(folder)
    for folder in groups:
        if not re.fullmatch(r'Season \d+|.+ \(\d{4}\)',folder.name): continue
        if not any(folder!=lib/c and folder.is_relative_to(lib/c) for lib in source_for for c in cats[lib]): continue
        shared={}
        safe=True
        for x in descendants(folder):
            if excluded(x) or x.is_symlink():
                safe=False; break
            if x.is_dir() or x in move or x in extra: continue
            if ((opt['nfo'] and x.name=='.plexmatch') or (x.suffix.lower() in meta and shared_art(x))):
                shared[x]=identity(x)
            else:
                safe=False; break
        if safe: extra.update(shared)
    return extra

def file_record(p,stamp):
    """记录路径所指文件及链接状态，用于预览与正式复核。"""
    st=p.lstat()
    check(stat.S_ISREG(st.st_mode) and p.resolve(strict=True)==p and
          [st.st_ino,st.st_size,st.st_mtime_ns]==stamp,'候选文件已改变')
    return [st.st_dev,*stamp,st.st_nlink,st.st_ctime_ns]

def prepare_batch(move):
    """只接受能在原候选中逐个核实所有目录项的附属文件。"""
    extra=sidecars(move)
    records={p:file_record(p,stamp) for p,stamp in {**move,**extra}.items()}
    groups={}
    for p in extra:
        key=tuple(records[p][:2])
        groups.setdefault(key,set()).add(p)
    held=set()
    for paths in groups.values():
        entries=set()
        for p in paths:
            parent=p.parent.stat()
            entries.add((parent.st_dev,parent.st_ino,p.name))
        if len(entries)!=len(paths) or any(records[p][4]!=len(paths) for p in paths):
            held.update(paths)
    approved={p:v for p,v in extra.items() if p not in held}
    manifest=[sorted((str(p),records[p]) for p in paths) for paths in (move,approved,held)]
    digest=hashlib.sha256(json.dumps(manifest,separators=(',',':')).encode()).hexdigest()
    return approved,held,digest

def delete_confirmed(move, known, expected):
    run=datetime.datetime.now().strftime('%Y%m%d-%H%M%S')+'-'+uuid.uuid4().hex[:8]
    extra,_,digest=prepare_batch(move)
    check(digest==expected,'清理清单已改变')
    batch={**move,**extra}
    remaining={}
    for p in extra:
        key=(p.lstat().st_dev,extra[p][0])
        remaining.setdefault(key,set()).add(p)
    def verify(p):
        root,=[r for r in source_for if any(p.is_relative_to(r/c) for c in cats[r])]
        check(not excluded(p) and p.resolve(strict=True)==p and identity(p)==batch[p] and p.stat().st_dev==root.stat().st_dev,'文件已改变')
        if p in move:
            check(p.lstat().st_nlink==1,'视频存在其他硬链接，停止删除')
            stamp,paths=known[str(p)]
            check(stamp==move[p] and paths and p.suffix.lower() in video,'来源记录异常')
            for name in paths:
                src=Path(name)
                check(src.is_relative_to(source_for[root]) and src.resolve()==src and missing(src),'来源已恢复或路径异常')
            check(p.lstat().st_nlink==1,'文件已重新关联')
        else:
            check(p.name=='.plexmatch' or p.suffix.lower() in meta,'附属文件类型异常')
            peers=remaining[(root.stat().st_dev,batch[p][0])]
            for q in peers:
                record=file_record(q,extra[q])
                check(record[0]==root.stat().st_dev and record[4]==len(peers),'附属文件链接已变化')
        return root
    for p in batch: verify(p)
    check(prepare_batch(move)[2]==expected,'清理清单已改变')
    with (home/('delete-'+run+'.jsonl')).open('x') as log:
        for p,stamp in batch.items():
            if p in extra:
                # 视频已先解除链接。若有视频恢复或新剧集进入，重新筛选并停止过期操作。
                scope=p.parent.parent if re.fullmatch(r'Season \d+',p.parent.name) else p.parent
                related={q:v for q,v in move.items() if q.is_relative_to(scope)}
                check(all(missing(q) for q in related) and sidecars(related).get(p)==stamp,
                      '附属文件已不符合清理条件')
            root=verify(p)
            peers=None if p in move else remaining[(root.stat().st_dev,stamp[0])]
            flags=os.O_DIRECTORY|os.O_NOFOLLOW|os.O_RDONLY
            fd=os.open(root,flags)
            try:
                for part in p.parent.relative_to(root).parts:
                    child=os.open(part,flags,dir_fd=fd)
                    os.close(fd)
                    fd=child
                check(os.path.samestat(os.fstat(fd),p.parent.stat()) and p.parent.resolve(strict=True)==p.parent,
                      '父目录已改变')
                st=os.stat(p.name,dir_fd=fd,follow_symlinks=False)
                check(stat.S_ISREG(st.st_mode) and st.st_dev==root.stat().st_dev and
                      [st.st_ino,st.st_size,st.st_mtime_ns]==stamp and
                      st.st_nlink==(1 if peers is None else len(peers)),'删除前文件已变化')
                os.unlink(p.name,dir_fd=fd)
                if peers is not None:
                    peers.remove(p)
            finally:
                os.close(fd)
            if p in move: print('已删除',' '.join(str(p).splitlines()),flush=True)
            log.write(json.dumps([str(p),stamp],ensure_ascii=False)+'\n')
            log.flush()
    if opt['empty']:
        parents=set()
        for p in batch:
            for folder in p.parents:
                if not any(folder!=lib/c and folder.is_relative_to(lib/c) for lib in source_for for c in cats[lib]): break
                parents.add(folder)
        for folder in sorted(parents,key=lambda x:-len(x.parts)):
            if any(s.is_relative_to(folder) for s in skips): continue
            check(folder.resolve()==folder,'目录路径异常')
            try: folder.rmdir()
            except OSError as e:
                if e.errno not in (errno.ENOTEMPTY,errno.ENOENT,errno.EEXIST): raise
    print('删除合计',len(move),'视频',len(extra),'附属文件',run)

def protect(apply):
    """Restrict this worker only. Fail closed if either kernel filter is unavailable."""
    import ctypes as c
    check(sys.platform=='linux' and os.uname().machine=='x86_64','不支持的内核平台')
    libc=c.CDLL(None,use_errno=True)
    def call(n,*args):
        res=libc.syscall(n,*args)
        if res<0: raise OSError(c.get_errno(),'Landlock 初始化失败')
        return res
    check(call(444,0,0,1)>=3,'Landlock ABI 不支持截断保护')
    # Handle all filesystem mutations through ABI 3; allow only state and library unlinks.
    write,remove,create,truncate=2,32,256,16384
    mask=c.c_uint64(0x7fff & ~(1|4|8))
    rules=call(444,c.byref(mask),8,0)
    class Rule(c.Structure):
        _layout_='ms'
        _pack_=1
        _fields_=[('rights',c.c_uint64),('parent_fd',c.c_int)]
    def allow(path,rights):
        check(path.resolve(strict=True)==path,'权限路径异常')
        fd=os.open(path,os.O_PATH|os.O_DIRECTORY|os.O_NOFOLLOW)
        try: call(445,rules,1,c.byref(Rule(rights,fd)),0)
        finally: os.close(fd)
    try:

        allow(home,write|remove|create|truncate)
        if apply:
            for r in source_for:
                for cat in cats[r]:
                    allow(r/cat,remove | (16 if opt['empty'] else 0))
        check(libc.prctl(38,1,0,0,0)==0,'无法限制权限')
        call(446,rules,0)
    finally: os.close(rules)
    # Landlock does not cover metadata-only operations.
    sc=c.CDLL('libseccomp.so.2')
    sc.seccomp_init.restype=c.c_void_p
    ctx=c.c_void_p(sc.seccomp_init(0x7fff0000))
    check(ctx.value,'seccomp 初始化失败')
    try:
        names=('chmod fchmod fchmodat chown fchown lchown fchownat utime utimes futimesat utimensat '
               'setxattr lsetxattr fsetxattr removexattr lremovexattr fremovexattr '
               'io_uring_setup io_uring_enter io_uring_register socket connect')
        numbers={sc.seccomp_syscall_resolve_name(name.encode()) for name in names.split()}
        check(min(numbers)>=0,'seccomp 系统调用解析失败')
        for nr in numbers|{452,463,466}: # x86-64 fchmodat2, setxattrat, removexattrat
            check(sc.seccomp_rule_add(ctx,0x50001,nr,0)==0,'seccomp 规则失败')
        check(sc.seccomp_load(ctx)==0,'seccomp 加载失败')
    finally: sc.seccomp_release(ctx)

def main(mode):
    check(mode in ('--preview','--apply'),'参数无效')
    os.umask(0o077)
    configure(json.load(sys.stdin))
    detected=mounts()
    home.mkdir(mode=0o700,exist_ok=True)
    check(mounts()==detected,'挂载身份变化')
    st=home.stat()
    print(f'STATE_READY {st.st_dev}:{st.st_ino}',file=sys.stderr,flush=True)
    protect(mode=='--apply' and opt['videos'])
    lock=os.open(home/'cleanup.lock',os.O_WRONLY|os.O_CREAT|os.O_NOFOLLOW,0o600)
    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    check(mounts()==detected,'挂载身份变化')
    previous=json.loads(state.read_text()) if state.exists() else {}
    pins=previous.get('volumes',{})
    validate_pins(pins,detected)
    mappings='\n'.join(f'{source_for[r]} | {r}' for r in source_for)
    # Preserve the pre-3.1.5 scope for identical categories on every volume.
    category_scope=','.join(next(iter(cats.values())))
    if len({tuple(v) for v in cats.values()})>1:
        # Preserve volume keys from 3.2 for unchanged single-pair mounts.
        category_scope={point:cats[lib] for point,item in detected.items()
                        for lib in cats if str(lib) in item['paths']}
        if len(category_scope)!=len(cats):
            category_scope={str(lib):values for lib,values in cats.items()}
    scope=[mappings,category_scope,opt.get('exclude') or '']
    if previous.get("scope"):
        former={x.split(" | ")[0] for x in previous["scope"][0].splitlines()}
        check(former.issubset({str(x) for x in source_for.values()}),"系统目录缺少原下载映射，停止清理")
    reset=previous.get('scope')!=scope or not pins or any(r not in pins for r in detected)
    if reset:
        current=inventory()
        for lib in source_for:
            check(any(links and Path(p).is_relative_to(lib) for p,(_,links) in current.items()),'缺少可验证的同卷硬链接')
        check(mounts()==detected,'挂载身份变化')
        for path,(_,old_sources) in previous.get("known",{}).items():
            check(not any(Path(path).is_relative_to(src) for src in source_for.values()),"下载目录覆盖旧媒体库")
            check(not any(Path(src).is_relative_to(lib) for lib in source_for for src in old_sources),"媒体库覆盖旧下载源")
        previous={}
    else: check(previous.get('version')==2 and previous.get('count',0)>0,'基线无效')
    if not reset:
        current=inventory()
        check(mounts()==detected,'挂载身份变化')
    check(current,'未读取到媒体文件')
    known,move,unknown=plan(previous.get('known',{}),current)
    now=time.time()
    since={str(p):previous.get('since',{}).get(str(p),now) for p in move}
    due={p:v for p,v in move.items() if now-since[str(p)]>=opt['grace']*3600 and opt['videos']}
    print('媒体库视频',len(current),'源文件存在',sum(bool(v[1]) for v in current.values()),'源文件消失',len(move),'待核实',len(unknown),flush=True)
    if reset: print("目录基线初始化，本轮不删除")
    for p in move: print('候选' if p in due else '暂缓',' '.join(str(p).splitlines()))
    for p in unknown[:15]: print('保留',' '.join(str(p).splitlines()))
    if opt['drop']>0:
        check(len(current)*100>=previous.get('count',0)*(100-opt['drop']),'媒体库数量异常减少')
    if opt['limit']>0 and len(due)>opt['limit']:
        # 专用退出码只用于删除前的上限拦截，避免从异常或文件名推断删除状态。
        print(f"LIMIT_EXCEEDED {len(due)} {opt['limit']}",file=sys.stderr,flush=True)
        if mode=='--apply':
            raise SystemExit(3)
    extra,held,digest=prepare_batch(due)
    for p in sorted(held):
        print('保留附属文件（无法核实全部硬链接）',' '.join(str(p).splitlines()))
    if mode=='--preview':
        if due: print('附属文件候选',len(extra))
        print('清理清单校验值',digest)
        return
    if 'expected_plan' in opt:
        check(opt['expected_plan']==digest,'预览与执行清单不一致，停止清理')
    if due:
        check(mounts()==detected,'挂载身份变化')
        check(inventory()==current and plan(known,current)[1]==move,'复核出现变化，跳过')
        check(mounts()==detected,'挂载身份变化')
        delete_confirmed(due,known,digest)
        for p in due:
            known.pop(str(p))
            since.pop(str(p))
    check(mounts()==detected,'挂载身份变化')
    tmp=home/(uuid.uuid4().hex+'.tmp')
    with tmp.open('x') as f:
        json.dump(dict(version=2,count=len(current)-len(due),known=known,scope=scope,since=since,volumes={**pins,**detected}),f,ensure_ascii=False)
    tmp.replace(state)

if __name__=='__main__':
    main(sys.argv[1] if len(sys.argv)==2 else '--preview')
