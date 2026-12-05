(function () {
    'use strict';

    // 分片大小必须与服务端 /upload/init 的 chunk_size 一致（10MB），否则整文件指纹对不上
    const CHUNK_SIZE = 10 * 1024 * 1024;
    const UPLOAD_CONCURRENCY = 3;   // 分片并发上传路数
    // FEED_COPIES: ghost copies for infinite scroll illusion (3 = [ghost | real | ghost])
    const FEED_COPIES = 3;
    // WINDOW_SIZE: 固定 5 格播放窗口（前 2 + 当前 + 后 2），滑动后空缺随机填充
// 索引：0,1 = 前 2 个；2 = 当前播放；3,4 = 后 2 个
    const WINDOW_SIZE = 5;

    // ---------------------------------------------------------------- DOM refs
    const viewport = document.getElementById('viewport');
    const pagesEl = document.getElementById('pages');
    const feeds = [
        document.getElementById('feed0'),
        document.getElementById('mainFeed'),
        document.getElementById('feed2')
    ];
    const pageDot = document.getElementById('pageDot');
    const videoContainer = document.getElementById('videoContainer');
    const videoLabel = document.getElementById('videoLabel');
    const videoOverlayBtns = document.getElementById('videoOverlayBtns');
    const overlayCompress = document.getElementById('overlayCompress');
    const overlayDelete = document.getElementById('overlayDelete');
    // 设置页头部「删除」按钮（替换原「设置」二字；使用位置：deleteCurrentVideo 绑定处）
    const btnDeleteCurrent = document.getElementById('btnDeleteCurrent');
    const edgeHintLeft = document.getElementById('edgeHintLeft');
    const edgeHintRight = document.getElementById('edgeHintRight');
    const infoName = document.getElementById('infoName');
    const infoSize = document.getElementById('infoSize');
    const infoTime = document.getElementById('infoTime');
    const infoProgress = document.getElementById('infoProgress');
    const infoIndex = document.getElementById('infoIndex');
    const videoCount = document.getElementById('videoCount');
    const randomSwitch = document.getElementById('randomSwitch');
    const autoplaySwitch = document.getElementById('autoplaySwitch');
    const speedOptions = document.getElementById('speedOptions');
    const seekTrack = document.getElementById('seekTrack');
    const seekFill = document.getElementById('seekFill');
    const seekThumb = document.getElementById('seekThumb');
    const seekLabel = document.getElementById('seekLabel');
    const playlistStrip = document.getElementById('playlistStrip');
    const uploadModal = document.getElementById('uploadModal');
    const dropZone = document.getElementById('dropZone');
    const fileInput = document.getElementById('fileInput');
    const progressArea = document.getElementById('progressArea');
    const progressTitle = document.getElementById('progressTitle');
    const progressFill = document.getElementById('progressFill');
    const progressText = document.getElementById('progressText');
    const cancelBtn = document.getElementById('cancelBtn');
    const fabUpload = document.getElementById('fabUpload');

    // R32: 手机长按不选文字/不弹 iOS 长按菜单（仅 /video 页面）。
    // 只阻止 selectstart/contextmenu 默认行为，不碰 touchstart/touchend，
    // 长按 5x + 松手切换播放/暂停的既有逻辑保持原样；主页面 / 不加载本文件。
    (function disableLongPressSelection() {
        const isEditable = (el) => !!(el && el.closest &&
            el.closest('input, textarea, [contenteditable="true"]'));
        document.addEventListener('selectstart', (e) => {
            if (!isEditable(e.target)) e.preventDefault();
        }, { passive: false });
        document.addEventListener('contextmenu', (e) => {
            if (!isEditable(e.target)) e.preventDefault();
        });
    })();

    // ---------------------------------------------------------------- state
    let videos = [];
    let activeIndex = 0;
    // playlistWindow: 固定5格「播放信息」队列（索引2=当前播放，0-1=前2，3-4=后2）
    // 每个元素为 {uuid, t} —— uuid 指向 videos[] 中的 name，t 为该视频当前播放进度（秒）
    // 上滑：每个位置从右侧邻居接收 (uuid, t)，最末格补随机 (uuid, t)
    // 下滑：每个位置从左侧邻居接收 (uuid, t)，最首格补随机 (uuid, t)
    let playlistWindow = [];
    let currentPage = 1;      // 0=info, 1=main, 2=settings
    let playing = true;
    let random = true;
    let autoplay = true;
    let playbackSpeed = 1;     // 第三页「播放速度」档位：1x / 2x / 7x，默认 1x
    let currentAbort = null;
    let longPressTimer = null;
    let longPressMoved = false;
    let longPressToggle = false;   // 长按已经切换过播放/暂停：松手时 handleTap 不再重复切换
    let lastTouchTs = 0;           // 最近一次 touch 时间：用于过滤浏览器补发的兼容 mouse 事件
    // 投屏会话：打开后一直有效，翻到下一个视频会自动把新视频推给电视（castFollow）。
    // castFile 记录电视上正在播的那个，避免同一集重复推。
    let castOn = false;
    let castFile = '';
    let castBusy = false;
    let castPending = false;
    let castAbort = false;
    let castFollowTimer = 0;
    let castHint = '';
    let castHintUntil = 0;
    let castSyncTimer = 0;
// 上次真正发给服务端的进度：位置变化 <0.75s 且暂停/倍速没变时不再刷 ctl。
// 电视端 VideoView seek 一次会重新缓冲，500ms 一条 ctl 会让 HLS 一直卡。
let castCtlLast = { pos: -1, paused: null, rate: -1 };
    let tvOnline = false;
    let tvAddr = '';
    // 投屏开关的创建依赖 AirPlay 按钮存在，所以真正的函数放在那个 if 块里；
    // 这里留一个外层引用，切视频时（applyIndex）才够得着。
    let castFollowHook = null;
    let castSeq = 0;
    let castEpoch = '';
    let castGen = 0;
    let castSwitching = false;
    let castInFlight = false;
    let castSwitchPending = '';
    let castSwitchPos = 0;

    const positions = new Map();  // 内存缓存，刷新丢失
    const POS_KEY = 'obs-play-pos-v1';  // localStorage key

    // 从 localStorage 恢复进度（容器存续内持久化）
    function localStorage2positions() {
        try {
            const raw = localStorage.getItem(POS_KEY);
            if (!raw) return;
            const obj = JSON.parse(raw);
            if (obj && typeof obj === 'object') {
                for (const [k, v] of Object.entries(obj)) positions.set(k, v);
            }
        } catch (_) {}
    }

    // 进度写入 localStorage
    function positions2localStorage() {
        try {
            const obj = Object.fromEntries(positions.entries());
            localStorage.setItem(POS_KEY, JSON.stringify(obj));
        } catch (_) {}
    }

    // ──────────────────────────── playlist window（5格播放信息队列）────────────────────────
    // playlistWindow = 固定 5 格 (uuid, t) 队列。
    // 索引 0,1 = 前 2 个；索引 2 = 当前播放；索引 3,4 = 后 2 个。
    // 上滑切下一个（shiftWindow(+1)）：位置 i ← 位置 i+1，索引 0 pop 掉，索引 4 补新随机
    // 下滑切上一个（shiftWindow(-1)）：位置 i ← 位置 i-1，索引 4 pop 掉，索引 0 补新随机
    // 随机补位：从 videos 随机选一个 uuid + 随机进度 t（0..duration）
    // 进度 t 的含义：该位置视频当时播放到的时间点；切换后会 seek 到该 t

    let _fillPool = [];  // 当前随机候选池（videos 数组）

    // 随机生成一个 (uuid, t) —— uuid 随机，t 在 duration 范围内随机
    function _makeRandomEntry() {
        if (videos.length === 0) return null;
        if (_fillPool.length === 0) {
            _fillPool = videos.slice();
            _shufflePool(_fillPool);
        }
        const v = _fillPool.pop();
        return { uuid: v ? v.name : null, t: _timeFor(v) };
    }

    // 进度 t：仅用于"刚创建一个新 entry"的初始值。
    // entry.t 一旦写下去就跟这个 entry 绑定，不能被 positions 覆盖。
    // 原因：同一视频可能在 5 格中以多个 entry 出现，每个 entry 各自有独立的播放历史；
    // 共享 positions 会让所有 entry 退化成同一个 t。
    function _timeFor(v) {
        if (!v) return 0;
        // 关闭随播 → 每个视频都从 00:00:00 开始；只有随机模式才给随机时间点
        if (!random) return 0;
        const dur = (Number.isFinite(v.duration) && v.duration > 0) ? v.duration : 60;
        return Math.max(0, Math.random() * Math.max(1, dur - 0.5));
    }

    // 顺序模式：以某个 entry 为基准，取列表里偏移 delta 的下一个/上一个视频（首尾环绕，进度 0）
    function _seqEntryFrom(refUuid, delta) {
        const n = videos.length;
        if (!n) return null;
        const i = (refUuid ? videos.findIndex(v => v.name === refUuid) : -1);
        const base = i >= 0 ? i : 0;
        const idx = ((base + delta) % n + n) % n;
        return { uuid: videos[idx].name, t: 0 };
    }

    // 取一个随机 uuid 的视频对象（不消耗 _fillPool）
    function _randomVideo() {
        if (videos.length === 0) return null;
        return videos[Math.floor(Math.random() * videos.length)];
    }

    function _shufflePool(pool) {
        for (let i = pool.length - 1; i > 0; i--) {
            const j = Math.floor(Math.random() * (i + 1));
            [pool[i], pool[j]] = [pool[j], pool[i]];
        }
        return pool;
    }

    function _makeFillPool() {
        // 候选池：videos 全集；_makeRandomEntry 自己从池中 pop（耗尽自动重新洗）
        _fillPool = videos.slice();
        _shufflePool(_fillPool);
    }

    function _nextFill() {
        if (_fillPool.length === 0) _makeFillPool();
        return _fillPool.pop() || null;
    }

    // 初始化队列：5 格 (uuid, t) 全部随机填充；中央格也是随机的（不强插 videos[activeIndex]）
    // 之后再用 playlistWindow[2].uuid 反查得到 activeIndex（见 _syncActiveIndexFromWindow）
    function initPlaylistWindow() {
        if (videos.length === 0) { playlistWindow = []; _fillPool = []; syncAppState(); return; }
        const n = videos.length;
        const w = new Array(WINDOW_SIZE);
        if (random) {
            for (let i = 0; i < WINDOW_SIZE; i++) w[i] = _makeRandomEntry();
        } else {
            // 顺序模式：中间格 = videos[0]，往后按列表顺序，往前绕到列表末尾
            for (let i = 0; i < WINDOW_SIZE; i++) {
                const idx = ((i - 2) % n + n) % n;
                w[i] = { uuid: videos[idx].name, t: 0 };
            }
        }
        playlistWindow = w;
        _syncActiveIndexFromWindow();
        syncAppState();
    }

    // 上滑(+1)/下滑(-1)切换到下一个/上一个视频（5 格队列）
    //
    // 索引布局：0,1 = 前 2 个；2 = 当前；3,4 = 后 2 个。
    //
    // 上滑（切下一个）：
    //   0 pop 掉，1 → 0，2 → 1，3 → 2，4 → 3，索引 4 补新随机 (uuid, t)
    //   中央 (索引 2) = 旧的 playlistWindow[3]（原样平移）—— 不重新选视频
    //
    // 下滑（切上一个）：
    //   4 pop 掉，3 → 4，2 → 3，1 → 2，0 → 1，索引 0 补新随机 (uuid, t)
    //   中央 (索引 2) = 旧的 playlistWindow[1]（原样平移）
    //
    // 中央 entry 是 playlistWindow 内部"原样平移"得到的，不再被 videos[activeIndex] 覆盖。
    // activeIndex 由 playlistWindow[2].uuid 反查得到（见 _activeIndexFromWindow）。
    function shiftWindow(delta) {
        _shiftWindowBySteps(delta > 0 ? 1 : (delta < 0 ? -1 : 0));
    }

    // 由 playlistWindow[2].uuid 反查 videos 数组里的索引，写入 activeIndex
    function _syncActiveIndexFromWindow() {
        if (videos.length === 0) return;
        const curUuid = playlistWindow[2] && playlistWindow[2].uuid;
        if (!curUuid) return;
        const idx = videos.findIndex(v => v.name === curUuid);
        if (idx >= 0) activeIndex = idx;
    }

    // 把 playlistWindow 向指定方向平移 steps 步（steps>0 上滑 / steps<0 下滑）
    // 每一步都按 shiftWindow 的规则：单端 pop + 单端补新随机 entry。
    // 中央 entry 永远是 playlistWindow 内部"原样平移"得到的，不重新选视频。
    function _shiftWindowBySteps(steps) {
        if (!steps || videos.length === 0) return;
        if (!playlistWindow || playlistWindow.length !== WINDOW_SIZE) {
            initPlaylistWindow();
            return;
        }
        // 在 shift 之前先把 video.currentTime 写回当前中央 entry 的 t
        // （切走后旧 playlistWindow[2] 会变成 playlistWindow[1]，其 t 必须保留最后播放时刻）
        // ended 后已经清 0 的条目不再用 currentTime(=duration) 覆盖，避免「已看完」又被写成末尾。
        if (!video._endedClear && isFinite(video.currentTime) && video.currentTime > 0.5
            && playlistWindow[2] && typeof playlistWindow[2] === 'object') {
            playlistWindow[2].t = video.currentTime;
        }
        if (steps > 0) {
            // 上滑 steps 次：每次都 0 pop、4 补新随机；连续执行 steps 次即可
            for (let s = 0; s < steps; s++) {
                const next = new Array(WINDOW_SIZE);
                for (let i = 0; i < WINDOW_SIZE - 1; i++) next[i] = playlistWindow[i + 1];
                next[WINDOW_SIZE - 1] = random
                    ? _makeRandomEntry()
                    : _seqEntryFrom(next[WINDOW_SIZE - 2] && next[WINDOW_SIZE - 2].uuid, 1);
                playlistWindow = next;
            }
        } else {
            const k = -steps;
            // 下滑 k 次：每次都 4 pop、0 补新随机
            for (let s = 0; s < k; s++) {
                const next = new Array(WINDOW_SIZE);
                for (let i = 1; i < WINDOW_SIZE; i++) next[i] = playlistWindow[i - 1];
                next[0] = random
                    ? _makeRandomEntry()
                    : _seqEntryFrom(next[1] && next[1].uuid, -1);
                playlistWindow = next;
            }
        }
        _syncActiveIndexFromWindow();
        syncAppState();
    }

    // 重建窗口：5 格全部随机填充（与 initPlaylistWindow 等价，targetIdx 参数不再使用）
    // 保留仅为兼容历史调用；播放列表顺序由 playlistWindow 自身维护，videos 数组的索引不再是切换依据
    function setPlaylistWindow(targetIdx) {
        initPlaylistWindow();
    }

    function syncAppState() {
        window._appState = {
            window: playlistWindow.map(v => v ? { uuid: v.uuid, t: v.t } : null),
            windowSize: playlistWindow.length,
        };
        window._allVideoNames = videos.map(v => v.name);
        window._playlistWindow = playlistWindow;
        window._activeIndex = activeIndex;
    }

    // ---------------------------------------------------------------- single video element (ONE instance only)
    const video = document.createElement('video');
    video.muted = false;
    video.loop = false;   // 不循环：播放完成触发 ended -> 自动切下一个视频（见下方 ended 监听）
    video.playsInline = true;
    video.preload = 'metadata';
    video.setAttribute('playsinline', '');
    video.setAttribute('webkit-playsinline', '');
    video.style.cssText = 'position:absolute;inset:0;width:100%;height:100%;object-fit:contain;background:#000;';
    videoContainer.appendChild(video);
    // 主播放器禁止被 AirPlay 接管：一旦设备的音频路由是电视，Safari 会把「下一个视频」
    // 也自动移交出去 → 手机黑屏、进度条失效。只允许隐藏的 tvVideo 移交。
    video.setAttribute('x-webkit-airplay', 'deny');
    try { video.disableRemotePlayback = true; } catch (e) {}

    // ---------------------------------------------------------------- 双播放器（AirPlay）
    // 手机端继续用上面的 video 播放；tvVideo 是隐藏的第二路，专门负责把流交给电视。
    // 电视由 Apple TV 自己解码，所以手机画面不受影响，两边靠时间戳同步。
    const tvVideo = document.createElement('video');
    tvVideo.muted = true;                 // 电视出声，手机不再重复出声
    tvVideo.setAttribute('playsinline', '');
    tvVideo.setAttribute('x-webkit-airplay', 'allow');
    tvVideo.style.cssText = 'position:fixed;left:-9999px;top:0;width:320px;height:180px;';
    document.body.appendChild(tvVideo);
    function tvWireless() { return !!tvVideo.webkitCurrentPlaybackTargetIsWireless; }

    // iOS 上 webkitExitFullscreen 不一定可靠，且 statechange 事件可能不触发，
    // 所以这里用「多种方式 + 轮询」确保移交后能退回页面，否则整页会被黑屏全屏挡住。
    function exitTvFullscreen() {
        try { if (tvVideo.webkitDisplayingFullscreen && tvVideo.webkitExitFullscreen) tvVideo.webkitExitFullscreen(); } catch (e) {}
        try { if (document.webkitFullscreenElement && document.webkitExitFullscreen) document.webkitExitFullscreen(); } catch (e) {}
        try { if (document.webkitFullscreenElement && document.webkitCancelFullScreen) document.webkitCancelFullScreen(); } catch (e) {}
    }

    // ---------------------------------------------------------------- HLS
    const _probe = document.createElement('video');
    const _canNativeHls = !!(_probe.canPlayType && _probe.canPlayType('application/vnd.apple.mpegurl'));
    const HAS_HLSJS = !!(window.Hls && window.Hls.isSupported && window.Hls.isSupported());
    const NATIVE_HLS = _canNativeHls && /^((?!chrome|android|crios|fxios|edg).)*safari/i.test(navigator.userAgent);
    function hlsCapable(v) { return !!(v && v.hls && v.hlsReady) && (NATIVE_HLS || HAS_HLSJS); }
    // 浏览器能直接播的容器；其余一律走 HLS 转码
    const BROWSER_OK_EXT = new Set(['mp4', 'm4v', 'webm']);
    let hlsInstance = null;

    const EMPTY_HTML =
        '<div class="empty-state">' +
        '<div class="empty-icon">🎬</div>' +
        '<p>还没有视频</p>' +
        '<p class="sub">长按空白处上传</p>' +
        '</div>';

    // ---------------------------------------------------------------- utils
    function fmtSize(bytes) {
        if (bytes < 1024) return bytes + ' B';
        if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + ' KB';
        if (bytes < 1024 * 1024 * 1024) return (bytes / 1024 / 1024).toFixed(1) + ' MB';
        return (bytes / 1024 / 1024 / 1024).toFixed(2) + ' GB';
    }
    function formatTime(t) {
        if (!t) return '-';
        return new Date(t).toLocaleString('zh-CN', { hour12: false });
    }
    // 秒数 -> 播放进度文案 (mm:ss / h:mm:ss)，供 seekLabel 使用
    function fmtClock(s) {
        if (!isFinite(s) || s < 0) s = 0;
        const total = Math.floor(s);
        const hh = Math.floor(total / 3600);
        const mm = Math.floor((total % 3600) / 60);
        const ss = total % 60;
        const pad = (x) => String(x).padStart(2, '0');
        return hh > 0 ? hh + ':' + pad(mm) + ':' + pad(ss) : mm + ':' + pad(ss);
    }
    function escapeHtml(s) {
        return String(s).replace(/[&<>"']/g, (c) => ({
            '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
        }[c]));
    }
    function sleep(ms) { return new Promise((r) => setTimeout(r, ms)); }

    // Pure-JS SHA-256
    const SHA256_K = [
        0x428a2f98,0x71374491,0xb5c0fbcf,0xe9b5dba5,0x3956c25b,0x59f111f1,0x923f82a4,0xab1c5ed5,
        0xd807aa98,0x12835b01,0x243185be,0x550c7dc3,0x72be5d74,0x80deb1fe,0x9bdc06a7,0xc19bf174,
        0xe49b69c1,0xefbe4786,0x0fc19dc6,0x240ca1cc,0x2de92c6f,0x4a7484aa,0x5cb0a9dc,0x76f988da,
        0x983e5152,0xa831c66d,0xb00327c8,0xbf597fc7,0xc6e00bf3,0xd5a79147,0x06ca6351,0x14292967,
        0x27b70a85,0x2e1b2138,0x4d2c6dfc,0x53380d13,0x650a7354,0x766a0abb,0x81c2c92e,0x92722c85,
        0xa2bfe8a1,0xa81a664b,0xc24b8b70,0xc76c51a3,0xd192e819,0xd6990624,0xf40e3585,0x106aa070,
        0x19a4c116,0x1e376c08,0x2748774c,0x34b0bcb5,0x391c0cb3,0x4ed8aa4a,0x5b9cca4f,0x682e6ff3,
        0x748f82ee,0x78a5636f,0x84c87814,0x8cc70208,0x90befffa,0xa4506ceb,0xbef9a3f7,0xc67178f2
    ];
    const SHA256_H0 = [0x6a09e667,0xbb67ae85,0x3c6ef372,0xa54ff53a,0x510e527f,0x9b05688c,0x1f83d9ab,0x5be0cd19];

    function createSha256() {
        const rotr = (x,n) => (x>>>n)|(x<<(32-n));
        const h = SHA256_H0.slice(); let buf = new Uint8Array(0), totalLen = 0;
        function compress(pad, off) {
            const w = new Uint32Array(64);
            for(let j=0;j<16;j++){const o=off+j*4;w[j]=(pad[o]<<24)|(pad[o+1]<<16)|(pad[o+2]<<8)|pad[o+3];}
            for(let j=16;j<64;j++){
                const s0=rotr(w[j-15],7)^rotr(w[j-15],18)^(w[j-15]>>>3);
                const s1=rotr(w[j-2],17)^rotr(w[j-2],19)^(w[j-2]>>>10);
                w[j]=(w[j-16]+s0+w[j-7]+s1)|0;
            }
            let a=h[0],b=h[1],c=h[2],d=h[3],e=h[4],f=h[5],g=h[6],hh=h[7];
            for(let j=0;j<64;j++){
                const S1=rotr(e,6)^rotr(e,11)^rotr(e,25);
                const ch=(e&f)^(~e&g);
                const t1=(hh+S1+ch+SHA256_K[j]+w[j])|0;
                const S0=rotr(a,2)^rotr(a,13)^rotr(a,22);
                const maj=(a&b)^(a&c)^(b&c);
                const t2=(S0+maj)|0;
                hh=g;g=f;f=e;e=(d+t1)|0;d=c;c=b;b=a;a=(t1+t2)|0;
            }
            h[0]=(h[0]+a)|0;h[1]=(h[1]+b)|0;h[2]=(h[2]+c)|0;h[3]=(h[3]+d)|0;
            h[4]=(h[4]+e)|0;h[5]=(h[5]+f)|0;h[6]=(h[6]+g)|0;h[7]=(h[7]+hh)|0;
        }
        return {
            update(chunk){
                totalLen+=chunk.length;
                if(buf.length>0){const c2=new Uint8Array(buf.length+chunk.length);c2.set(buf);c2.set(chunk,buf.length);buf=c2;}
                else buf=chunk;
                const full=Math.floor(buf.length/64)*64;
                for(let i=0;i<full;i+=64)compress(buf,i);
                buf=buf.slice(full);
            },
            digestHex(){
                const bitLen=totalLen*8,hi=Math.floor(bitLen/0x100000000),lo=bitLen>>>0;
                const rem=buf.length,padLen=rem<56?64-rem:128-rem;
                const pd=new Uint8Array(rem+padLen);pd.set(buf);pd[rem]=0x80;
                pd[pd.length-8]=(hi>>>24)&0xff;pd[pd.length-7]=(hi>>>16)&0xff;pd[pd.length-6]=(hi>>>8)&0xff;pd[pd.length-5]=hi&0xff;
                pd[pd.length-4]=(lo>>>24)&0xff;pd[pd.length-3]=(lo>>>16)&0xff;pd[pd.length-2]=(lo>>>8)&0xff;pd[pd.length-1]=lo&0xff;
                for(let i=0;i<pd.length;i+=64)compress(pd,i);
                let hex='';
                for(let i=0;i<8;i++)hex+=(h[i]>>>28&0xf).toString(16)+(h[i]>>>24&0xf).toString(16)+(h[i]>>>20&0xf).toString(16)+(h[i]>>>16&0xf).toString(16)+(h[i]>>>12&0xf).toString(16)+(h[i]>>>8&0xf).toString(16)+(h[i]>>>4&0xf).toString(16)+(h[i]&0xf).toString(16);
                return hex;
            }
        };
    }

    async function sha256(buffer) {
        if (crypto.subtle) { try { const d = await crypto.subtle.digest('SHA-256', buffer); return Array.from(new Uint8Array(d)).map(b => b.toString(16).padStart(2,'0')).join(''); } catch(e) {} }
        const ctx = createSha256(); ctx.update(new Uint8Array(buffer)); return ctx.digestHex();
    }

    // 上传/接口地址：由服务端在 /video 页面注入的 __OCS_CFG__.hosts 决定（优先宿主本地地址，失败回退对外域名）。
    // 不再写死 localhost:19082 —— 那样换机器部署（19086 / NAS）会去拉别的机器的视频列表。
    const OBS_HOSTS = (window.__OCS_CFG__ && Array.isArray(window.__OCS_CFG__.hosts) && window.__OCS_CFG__.hosts.length)
        ? window.__OCS_CFG__.hosts.slice()
        : [location.origin];
    let _obsBasePromise = null;
    function obsBase() {
        if (!_obsBasePromise) {
            _obsBasePromise = (async function () {
                for (const h of OBS_HOSTS) {
                    try {
                        const ctl = (typeof AbortController !== 'undefined') ? new AbortController() : null;
                        const t = setTimeout(() => { if (ctl) { try { ctl.abort(); } catch (e) {} } }, 1200);
                        await fetch(h + '/health', { method: 'HEAD', mode: 'no-cors', cache: 'no-store', signal: ctl ? ctl.signal : undefined });
                        clearTimeout(t);
                        return h;
                    } catch (e) { /* 换下一个 host */ }
                }
                return '';   // 都不可达：回退为相对当前页 origin
            })();
        }
        return _obsBasePromise;
    }
    async function obsFetch(url, opts) {
        const base = await obsBase();
        return fetch(base + url, opts);
    }
    obsBase();   // 页面加载即预热探测

    async function jsonFetch(url, opts) {
        const res = await obsFetch(url, opts);
        const text = await res.text();
        let data; try { data = JSON.parse(text); } catch (e) { data = { raw: text }; }
        if (!res.ok) throw new Error(data.error || data.raw || ('HTTP ' + res.status));
        return data;
    }

    function shuffle(arr) {
        for (let i = arr.length - 1; i > 0; i--) {
            const j = Math.floor(Math.random() * (i + 1));
            [arr[i], arr[j]] = [arr[j], arr[i]];
        }
        return arr;
    }

    // ---------------------------------------------------------------- page navigation
    function setPage(n) {
        n = Math.max(0, Math.min(2, n));
        if (n === currentPage) return;
        recordActivePosition();
        currentPage = n;
        viewport.dataset.page = n;
        pagesEl.style.setProperty('--page', n);
        buildPageDots();
        // 页间切换必须保持播放：无论切页前是播放还是暂停，切页后一律恢复播放，绝不暂停。
        // （先强制播放态，再按新页面应用速率，最后 ensurePlaying 确保真的在播）
        playing = true;
        applyPagePlayback();
        ensurePlaying();
    }

    // ---------------------------------------------------------------- playback effect per page
    // 第一页 = -3 倍速倒放：直接把 video.playbackRate 设成负值（Safari 等支持负播放速率的
    // 浏览器会真正以 -3x 倒放）。个别浏览器给 playbackRate 赋负值会抛 NotSupportedError
    // （如 Chrome），此时才退化为兜底方案：冻结时间轴（playbackRate = 0，视频仍处于播放态、
    // 不暂停）+ 每 tick 把 currentTime 回退 REVERSE_RATE * dt 秒，净速度同样是精确的 -3x。
    const REVERSE_RATE = 3;        // 倒放倍速：-3x
    const REVERSE_TICK_MS = 120;   // 兜底模式的回退间隔
    let nativeReverse = null;      // null=未探测；true=原生负速率可用；false=需兜底
    let reverseActive = false;     // 当前是否处于倒放状态
    let reverseTimer = null;
    let reverseLastTs = 0;

    // 探测浏览器是否支持负 playbackRate：赋值 -1 后读回仍为负即支持；抛异常即不支持
    function supportsNegativeRate() {
        if (nativeReverse !== null) return nativeReverse;
        let prev = 1;
        try { prev = video.playbackRate; } catch (_) {}
        try {
            video.playbackRate = -1;
            nativeReverse = video.playbackRate < 0;
        } catch (_) {
            nativeReverse = false;
        }
        try { video.playbackRate = prev > 0 ? prev : 1; } catch (_) {}
        return nativeReverse;
    }

    function stopReverse() {
        reverseActive = false;
        if (reverseTimer !== null) { clearInterval(reverseTimer); reverseTimer = null; }
        reverseLastTs = 0;
    }

    // 统一「保播放」入口：保证视频一定处于正在播放状态，绝不暂停。
    // 自动播放策略（无用户手势 / 移动端浏览器）拒绝未静音 play() 时，退回静音继续播放
    // （muted autoplay 通常被允许），而不是停在暂停态。
    // 使用位置：setPage（页间切换）、applyPagePlayback、updatePlayback、canplay、ended 倒放分支
    function ensurePlaying() {
        if (videos.length === 0) return;
        video.muted = false;
        const p = video.play();
        if (p && p.catch) p.catch(() => {
            video.muted = true;
            const p2 = video.play();
            if (p2 && p2.catch) p2.catch(() => {});
        });
    }

    // 开始倒放（幂等：切视频 / 切页后重复调用也会重新应用正确速率）
    function startReverse() {
        reverseActive = true;
        if (supportsNegativeRate()) {
            if (reverseTimer !== null) { clearInterval(reverseTimer); reverseTimer = null; reverseLastTs = 0; }
            video.playbackRate = -REVERSE_RATE;   // 直接负速率倒放
            return;
        }
        try { video.playbackRate = 0; } catch (_) {}  // 冻结时间轴，视频不暂停
        if (reverseTimer === null) {
            reverseLastTs = 0;
            reverseTimer = setInterval(reverseTick, REVERSE_TICK_MS);
        }
    }

    // 兜底模式：时间轴已冻结，按精确 3 倍向后 seek
    function reverseTick() {
        const now = Date.now();
        if (!reverseLastTs) { reverseLastTs = now; return; }
        const dt = Math.min((now - reverseLastTs) / 1000, 0.5);
        reverseLastTs = now;
        if (!playing) return;                     // 用户主动暂停时不倒放
        const dur = video.duration;
        if (!isFinite(dur) || dur <= 0) return;
        let t = video.currentTime - REVERSE_RATE * dt;
        if (t <= 0) t = Math.max(0, dur - 0.2);   // 倒到开头则回到结尾，持续倒放
        try { video.currentTime = t; } catch (_) {}
    }

    // 原生倒放走到视频开头时浏览器会停下，跳回结尾保持连续倒放
    video.addEventListener('timeupdate', () => {
        if (!reverseActive || !nativeReverse || !playing) return;
        if (video.currentTime > 0.15) return;
        const dur = video.duration;
        if (!isFinite(dur) || dur <= 0) return;
        try { video.currentTime = Math.max(0, dur - 0.2); } catch (_) {}
        video.play().catch(() => {});
    });

    function applyPagePlayback() {
        if (videos.length === 0) { stopReverse(); return; }

        // 所有页面都保持播放状态，不暂停视频（保活机制）
        if (currentPage === 0) {
            // 第一页（信息页）：永远 -3 倍速倒放
            fastSpeed = false;
            startReverse();
        } else {
            // 第二页（主视频页）/ 第三页（设置页）：
            // 受第三页「播放速度」UI 的 playbackSpeed 控制，长按 5x 覆盖
            stopReverse();
            video.playbackRate = fastSpeed ? 5 : playbackSpeed;
        }
        // 确保视频保持播放状态（含自动播放策略兜底），绝不因切页暂停
        if (playing) {
            ensurePlaying();
        }
    }

    // ---------------------------------------------------------------- render feed (placeholder items only — NO video elements)
    function renderFeeds() {
        feeds.forEach(f => { f.innerHTML = ''; });

        // 从 localStorage 恢复进度（容器存续内持久化，刷新页面后仍生效）
        localStorage2positions();

        if (videos.length === 0) {
            feeds.forEach(f => { f.innerHTML = EMPTY_HTML; });
            videoLabel.textContent = '';
            video.src = '';
            destroyHls();
            updateInfo();
            playlistWindow = [];
            if (playlistStrip) playlistStrip.innerHTML = '';
            syncAppState();
            return;
        }

        initPlaylistWindow();  // 5 格 (uuid, t) 全部随机；activeIndex 由 playlistWindow[2].uuid 反查
        loadVideoForIndex(2);  // 中间格

        feeds.forEach(feed => {
            for (let c = 0; c < FEED_COPIES; c++) {
                playlistWindow.forEach((entry) => {
                    const item = document.createElement('div');
                    item.className = 'video-item';
                    item._vid = entry ? entry.uuid : null;  // video name for lookup
                    feed.appendChild(item);
                });
            }
        });

        feeds.forEach(f => scrollToIndex(f, 2));
        buildPageDots();
        loadVideoForIndex(2);
        renderPlaylistStrip();  // 设置页上方播放列表条
        updateInfo();
        feedReady = true;  // 初始化完成，启用 scroll handler
    }

    // ---------------------------------------------------------------- feed scroll
    // feed 渲染 playlistWindow × 3 副本（共 15 格）。中间副本的当前视频（窗口索引 2）
    // 始终在 scrollTop = playlistWindow.length * h = 5 * h（初始定位）。
    // 后续 scroll 由 vertAnimateTo 接管，applyIndex 不再调用 scrollToIndex。
    const MIDDLE_CURRENT_TOP = WINDOW_SIZE;
    function scrollToIndex(feed, idx) {
        if (videos.length === 0) { feed.scrollTop = 0; return; }
        feed._progScrollUntil = Date.now() + 60;
        feed.scrollTo({ top: MIDDLE_CURRENT_TOP * feed.clientHeight, behavior: 'instant' });
    }

    let feedReady = false;  // false=初始化期间，跳过 scroll handler 的 applyIndex

    feeds.forEach(feed => {
        feed.addEventListener('scroll', () => {
            if (videos.length === 0 || Date.now() < (feed._progScrollUntil || 0)) return;
            clearTimeout(feed._scrollTimer);
            feed._scrollTimer = setTimeout(() => {
                if (!feedReady) return;  // 初始化期间不响应
                const h = Math.max(1, feed.clientHeight);
                const n = playlistWindow.length;
                let vis = Math.round(feed.scrollTop / h);
                // 无限滚动副本跳转：只修正 scrollTop，不重建窗口（窗口重建由 vertAnimateTo 处理）
                if (vis < n) { feed._progScrollUntil = Date.now() + 60; feed.scrollTo({ top: (vis + n) * h, behavior: 'instant' }); return; }
                if (vis >= 2 * n) { feed._progScrollUntil = Date.now() + 60; feed.scrollTo({ top: (vis - n) * h, behavior: 'instant' }); return; }
            }, 120);
        });
    });

    function applyIndex(delta) {
        // delta: +1 切到下一个视频（按 playlistWindow 上滑 1 次：playlistWindow[3] 落到中央）
        // delta: -1 切到上一个视频（按 playlistWindow 下滑 1 次：playlistWindow[1] 落到中央）
        // 中央 entry 是 playlistWindow 内部"原样平移"得到的，不再依赖 videos 数组的 activeIndex。
        if (!delta || videos.length === 0) return;
        recordActivePosition();
        shiftWindow(delta);
        playing = autoplay;
        // 翻页动画（300ms）：旧视频翻出 → 切换 src → 新视频从另一侧翻入。
        // 视频源切换由 _videoFlipPage 内部负责（80ms 后），不要在这里预加载。
        _videoFlipPage(delta);
        updateInfo();
        updatePlayback();
        // 5 格重新平移 + 单端补新随机 → 必须重渲染 strip，不能只调 updatePlaylistStripActive
        // （后者只更新 active 状态和时间/进度，不重建 DOM）
        renderPlaylistStrip();
        // 投屏开着的话，电视跟着换到新视频
        if (castFollowHook) castFollowHook();
    }

    // 把 playlistWindow（5 格 (uuid, t)）渲染到设置页上方的播放列表条
    // 每格 = 一个队列位置：uuid = 该位置的视频名，t = 该视频被播到的时刻
    // 中央格（playlistWindow[2]）= 当前播放；0,1 = 前 2；3,4 = 后 2
    // 视觉上呈现"完整播放队列视图"，每个条目都展示自己的播放信息
    // （文件名、已播时长 mm:ss、总时长 mm:ss、进度条、状态徽标）
    function renderPlaylistStrip() {
        if (!playlistStrip) return;
        playlistStrip.innerHTML = '';
        if (!playlistWindow || playlistWindow.length === 0) return;

        // 用 name -> video 对象 建索引，用于查 duration / size 等元信息
        const videoByName = new Map();
        for (const v of videos) videoByName.set(v.name, v);

        playlistWindow.forEach((entry, idx) => {
            const item = document.createElement('div');
            const isActive = idx === 2;
            item.className = 'pl-item' + (isActive ? ' active' : '');
            item.dataset.widx = String(idx);
            // 位置标签：前 2 / 当前 / 后 2
            const posLabel = idx < 2 ? '前 ' + (2 - idx) : idx === 2 ? '当前' : '后 ' + (idx - 2);

            const v = entry && entry.uuid ? videoByName.get(entry.uuid) : null;
            const nameStr = entry && entry.uuid ? entry.uuid : '(空)';
            // 当前播放进度（中央格走实时 video.currentTime；其他格用 playlistWindow[i].t）
            const liveT = (isActive && isFinite(video.currentTime)) ? video.currentTime : 0;
            const t = isActive ? liveT : (entry && typeof entry.t === 'number' && isFinite(entry.t)) ? entry.t : 0;
            const dur = v && Number.isFinite(v.duration) && v.duration > 0 ? v.duration : 0;
            const pct = dur > 0 ? Math.max(0, Math.min(100, (t / dur) * 100)) : 0;

            // 状态：未播（t 几乎为 0）/ 已看到 X / 播放中
            let statusText, statusClass;
            if (isActive) {
                statusText = '播放中'; statusClass = 'pl-status-playing';
            } else if (t <= 0.5) {
                statusText = '未播'; statusClass = 'pl-status-unwatched';
            } else {
                statusText = '看到 ' + fmtClock(t); statusClass = 'pl-status-watched';
            }

            const timeText = dur > 0
                ? fmtClock(t) + ' / ' + fmtClock(dur)
                : fmtClock(t) + ' / --:--';

            item.title = nameStr + '\n' + timeText + (dur > 0 ? '  (' + Math.round(pct) + '%)' : '') + '\n' + statusText;
            item.innerHTML =
                '<div class="pl-head">' +
                    '<span class="pl-pos">' + posLabel + '</span>' +
                    '<span class="pl-status ' + statusClass + '">' + escapeHtml(statusText) + '</span>' +
                '</div>' +
                '<div class="pl-row">' +
                    '<span class="pl-name">' + escapeHtml(nameStr) + '</span>' +
                    '<span class="pl-time">' + escapeHtml(timeText) + '</span>' +
                '</div>' +
                '<div class="pl-bar"><div class="pl-bar-fill" style="width:' + pct.toFixed(1) + '%"></div></div>';

            item.addEventListener('click', () => {
                const targetIdx = Number(item.dataset.widx);
                if (targetIdx === 2) return;  // 点击当前格不做任何事
                // 用户点击的是 playlistWindow 中的某个 entry —— 按 shift 算法把它"平移"到中央。
                // 中央 entry 是 playlistWindow 内部"原样平移"得到的，不重新选视频、不复制 t：
                //   点 idx=3 → 上滑 1 次（playlistWindow[3] 原样落到 playlistWindow[2]，旧 playlistWindow[0] 被 pop 掉）
                //   点 idx=4 → 上滑 2 次
                //   点 idx=1 → 下滑 1 次
                //   点 idx=0 → 下滑 2 次
                // 远端补新随机 entry：idx=4 时 playlistWindow[4] 也要补新一次（idx=0 时 playlistWindow[0] 也要补新一次）
                const steps = targetIdx - 2;
                recordActivePosition();
                _shiftWindowBySteps(steps);
                // 翻页动画：steps ≠ 0 时按方向翻一次（即便 |steps|>1 也只翻 1 张卡片，
                // 用户能从 playlistWindow 列表里看到 playlistWindow[2] 的变化幅度）
                if (steps !== 0) _videoFlipPage(steps);
                else updateInfo();
                updatePlayback();
                renderPlaylistStrip();
                if (castFollowHook) castFollowHook();
            });
            playlistStrip.appendChild(item);
        });
        scrollActiveStripIntoView();
    }

    // 切换高亮 + 平滑滚到中间（让中央格始终在可视范围内）
    function updatePlaylistStripActive() {
        if (!playlistStrip) return;
        const items = playlistStrip.querySelectorAll('.pl-item');
        // 用 name -> video 对象 建索引，用于查 duration
        const videoByName = new Map();
        for (const v of videos) videoByName.set(v.name, v);

        items.forEach((it, i) => {
            if (i === 2) it.classList.add('active');
            else it.classList.remove('active');
            // 同时把 playlistWindow 自身的最新 t 同步回条目（中央格每 500ms 实时 t 已更新）
            const entry = playlistWindow[i];
            if (!entry) return;
            const v = entry.uuid ? videoByName.get(entry.uuid) : null;
            const dur = v && Number.isFinite(v.duration) && v.duration > 0 ? v.duration : 0;
            // 中央格：实时 video.currentTime；其他格：playlistWindow[i].t
            const t = (i === 2 && isFinite(video.currentTime))
                ? video.currentTime
                : (typeof entry.t === 'number' && isFinite(entry.t) && entry.t > 0) ? entry.t : 0;
            const pct = dur > 0 ? Math.max(0, Math.min(100, (t / dur) * 100)) : 0;

            const tEl = it.querySelector('.pl-time');
            if (tEl) {
                const timeText = dur > 0
                    ? fmtClock(t) + ' / ' + fmtClock(dur)
                    : fmtClock(t) + ' / --:--';
                tEl.textContent = timeText;
            }
            const barEl = it.querySelector('.pl-bar-fill');
            if (barEl) barEl.style.width = pct.toFixed(1) + '%';

            // 中央格的状态徽标始终是"播放中"，其他格根据 t 重新评估
            const statusEl = it.querySelector('.pl-status');
            if (statusEl && i !== 2) {
                if (t <= 0.5) {
                    statusEl.textContent = '未播';
                    statusEl.className = 'pl-status pl-status-unwatched';
                } else {
                    statusEl.textContent = '看到 ' + fmtClock(t);
                    statusEl.className = 'pl-status pl-status-watched';
                }
            }
        });
        scrollActiveStripIntoView();
    }

    function scrollActiveStripIntoView() {
        if (!playlistStrip) return;
        const active = playlistStrip.querySelector('.pl-item.active');
        if (!active) return;
        const stripRect = playlistStrip.getBoundingClientRect();
        const itemRect = active.getBoundingClientRect();
        // 把 .active 滚到 strip 竖直中间（竖向布局后中央格是 playlistWindow[2]）
        const offset = (itemRect.top - stripRect.top) - (stripRect.height / 2 - itemRect.height / 2);
        playlistStrip.scrollBy({ top: offset, behavior: 'smooth' });
    }

    // 切源时翻页动画（仅动 video 元素一次，300ms）：
    //   - delta > 0（上滑切下一个）：旧视频 translateY(-100%) + opacity 0 翻出，
    //     新视频从 translateY(100%) 翻入到 0
    //   - delta < 0（下滑切上一个）：旧视频 translateY(100%) + opacity 0 翻出，
    //     新视频从 translateY(-100%) 翻入到 0
    // 翻页动画等价于"翻了一张卡片"——用户能从单次翻页清楚看到"翻了一页"。
    // 连击 N 次 = 翻 N 张卡片；队列机制让连击动画连贯（不会中断正在进行的那一次）。
    let _flipNextTid = null;
    let _flipDoneTid = null;
    let _flipQueue = [];
    function _videoFlipPage(delta) {
        if (!delta) return;
        // 累积到队列：每次切源都入队，调度器逐个执行
        _flipQueue.push(delta);
        if (_flipNextTid) return;  // 已有动画在跑，新入队的等下一次启动
        _flipNextTid = setTimeout(() => { _flipNextTid = null; _flipPageStep(); }, 0);
    }

    // 执行一次完整的翻页动画（300ms）
    function _flipPageStep() {
        const delta = _flipQueue.shift();
        if (!delta) return;

        const dir = delta > 0 ? 'up' : 'down';
        // 1) 旧视频翻出（video 元素本身 translateY 翻出 + opacity 0）
        videoContainer.classList.remove('is-flip-up', 'is-flip-down', 'is-flip-pre-up', 'is-flip-pre-down', 'is-flipping-in');
        videoContainer.classList.add('is-flip-' + dir);

        // 2) 视频源切换在 80ms 后触发（旧视频已开始翻出，视觉上看起来是同一张翻页）
        setTimeout(() => {
            loadVideoForIndex(2);
            // 3) 切到新视频后立即把 videoContainer 放到另一侧（屏幕外），下一帧翻入
            videoContainer.classList.remove('is-flip-up', 'is-flip-down');
            videoContainer.classList.add('is-flip-pre-' + dir);
            requestAnimationFrame(() => requestAnimationFrame(() => {
                videoContainer.classList.remove('is-flip-pre-up', 'is-flip-pre-down');
                videoContainer.classList.add('is-flipping-in');
            }));
        }, 80);

        // 4) 收尾（380ms）：清理动画 class；继续队列里下一个
        _flipDoneTid = setTimeout(() => {
            videoContainer.classList.remove('is-flip-up', 'is-flip-down', 'is-flip-pre-up', 'is-flip-pre-down', 'is-flipping-in');
            _flipDoneTid = null;
            if (_flipQueue.length > 0) {
                // 队列里还有，继续翻下一页
                _flipPageStep();
            }
        }, 380);
    }

    // ---------------------------------------------------------------- single video player
    // 恢复进度时，距结尾不足 1 秒的已保存进度视为「已看完」，一律从 0 开始，
    // 避免切回视频后立即触发 ended、又自动跳到下一条（看起来像卡住）。
    const RESUME_END_GUARD = 1.0;

    function loadVideoForIndex(idx) {
        if (videos.length === 0) return;
        // 当前视频来自 playlistWindow 中间格（索引 2）的 (uuid, t)
        const entry = playlistWindow[2];
        if (!entry || !entry.uuid) return;
        const v = videos.find(x => x.name === entry.uuid) || videos[idx];
        if (!v) return;

        destroyHls();

        // Restore position: 严格取 playlistWindow entry 自己的 t（不再读 positions）
        // 因为 entry.t 是 entry 自身的属性，不能跨 entry 共享
        const seekT = (typeof entry.t === 'number' && isFinite(entry.t) && entry.t > 0)
            ? entry.t : 0;
        // 关闭随播：不管 entry.t 是多少，一律从头播（00:00:00）
        let restoreT = random ? seekT : 0;
        // 如果列表里已有 duration：近结尾的保存进度直接重置为 0。
        // duration 未知时保持原值，等 loadedmetadata/durationchange 拿到真实 duration
        // 后在 applyPendingSeek 里再判断。
        if (restoreT > 0 && isFinite(v.duration) && v.duration > 0
            && restoreT >= v.duration - RESUME_END_GUARD) {
            restoreT = 0;
        }
        video._pendingSeek = restoreT;
        // 新源开始加载：恢复正常进度记录（上一段的 ended 清空标记到此为止）
        video._endedClear = false;

        if (v.hls && v.hlsReady && hlsCapable(v)) {
            video.src = '';
            if (video.children.length) video.innerHTML = '';
            const sHls = document.createElement('source');
            sHls.src = v.hls; sHls.type = 'application/vnd.apple.mpegurl';
            video.appendChild(sHls);
            if (NATIVE_HLS) {
                video.src = v.hls;
            } else if (HAS_HLSJS) {
                attachHls(v);
            }
        } else {
            if (video.children.length) video.innerHTML = '';
            const sDirect = document.createElement('source');
            sDirect.src = v.url;
            const ext = (v.name.split('.').pop() || '').toLowerCase();
            sDirect.type = ext === 'webm' ? 'video/webm' : ext === 'mov' ? 'video/quicktime' : ext === 'mkv' ? 'video/x-matroska' : ext === 'm4v' ? 'video/x-m4v' : ext === 'ogv' ? 'video/ogg' : 'video/mp4';
            video.appendChild(sDirect);
            video.src = v.url;
            // 浏览器放不了的容器（mkv / avi / ts …）：让服务器转一份 HLS，转好再切过去。
            // 不这么做的话，用户只会看到「格式不支持」。
            if (!BROWSER_OK_EXT.has(ext) && !v._hlsTried) {
                v._hlsTried = true;
                videoLabel.textContent = escapeHtml(v.name) + '  ·  转码中，稍等…';
                fetch('/api/hls/build', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ name: v.name }),
                }).then(r => r.json()).then(d => {
                    if (d && d.ready) {
                        v.hlsReady = true;
                        v.hls = '/hls/' + encodeURIComponent(v.name) + '/index.m3u8';
                        loadVideoForIndex(activeIndex);   // 转好了重新加载这一集（这次走 HLS）
                    }
                }).catch(() => {});
            }
        }

        videoLabel.textContent = escapeHtml(v.name) + '  ·  ' + fmtSize(v.size);

        // 字幕：服务器找同名 srt/ass 或从 mkv 里抽内嵌文本轨，转成 WebVTT 后挂到 video 上
        (function attachSubs() {
            if (video._subsFor === v.name) return;      // 同一集只挂一次
            video._subsFor = v.name;
            fetch('/api/subs?name=' + encodeURIComponent(v.name), { cache: 'no-store' })
                .then(r => r.json())
                .then(d => {
                    if (!d || !d.ok || !d.tracks || !d.tracks.length) return;
                    const t = d.tracks[0];
                    const track = document.createElement('track');
                    track.kind = 'subtitles';
                    track.label = t.label || '字幕';
                    track.srclang = t.lang || 'und';
                    track.src = t.url;
                    track.default = true;
                    video.appendChild(track);
                })
                .catch(() => {});
        })();
        video.preload = 'metadata';
        // 切源后保持用户选择的 playbackSpeed（不继承上一源的 5x 长按残留）
        fastSpeed = false;
        video.playbackRate = playbackSpeed;
        applyPagePlayback();
        // 切源时把 AirPlay 状态收拾干净：暂停电视那一路、清掉高亮、
        // 主播放器解除静音（上一次移交留下的），避免切完视频就黑屏/没声音。
        const tvSrc = (v.hls && v.hlsReady) ? v.hls : v.url;
        if (tvVideo.getAttribute('src') !== tvSrc) {
            try { tvVideo.pause(); } catch (e) {}
            tvVideo.src = tvSrc;
        }
        if (airplayBtn) airplayBtn.classList.remove('active');
        video.muted = false;
    }

    function attachHls(v) {
        if (!window.Hls || !window.Hls.isSupported()) return;
        if (hlsInstance) { try { hlsInstance.destroy(); } catch(e){} hlsInstance = null; }
        hlsInstance = new window.Hls({ maxBufferLength: 120 });
        hlsInstance.loadSource(v.hls);
        hlsInstance.attachMedia(video);
        let netR = 0, medR = 0;
        hlsInstance.on(window.Hls.Events.ERROR, (evt, data) => {
            if (!data || !data.fatal) return;
            if (data.type === window.Hls.ErrorTypes.NETWORK_ERROR && netR < 1) { netR++; hlsInstance.startLoad(); }
            else if (data.type === window.Hls.ErrorTypes.MEDIA_ERROR && medR < 1) { medR++; hlsInstance.recoverMediaError(); }
            else { destroyHls(); video.src = v.url; }
        });
    }

    function destroyHls() {
        if (hlsInstance) { try { hlsInstance.destroy(); } catch(e){} hlsInstance = null; }
    }

    function recordActivePosition() {
        // 把 video.currentTime 写回 playlistWindow[2].t —— 这是"当前中央 entry 自己"的进度
        // 不写 positions Map：positions 是跨 entry 全局共享的，会污染同名 entry 的独立历史
        if (videos.length === 0) return;
        const entry = playlistWindow[2];
        if (!entry) return;
        // ended 后已清 0 的条目不再写回 currentTime(=duration)
        if (video._endedClear) return;
        if (isFinite(video.currentTime) && video.currentTime > 0.5) {
            entry.t = video.currentTime;
            // 持久化（仍可走 positions2localStorage，但 data 应是 playlistWindow[2] 当前 t）
            // 这里保守不动：上一版的 positions 用法现在不被任何地方读取，等下一次清理 PR 再删
        }
    }

    // ---------------------------------------------------------------- playback
    function updatePlayback() {
        if (videos.length === 0) return;

        // 进度完全由 entry.t 主导（loadVideoForIndex 已经写入 video._pendingSeek，
        // 在 loadedmetadata / canplay 时 seek）。这里不再读 positions —— 否则会把
        // 同名视频的"全局最后位置"强加给当前 entry，破坏 entry 之间进度独立。
        const v = videos[activeIndex];
        if (!v) return;

        if (playing) {
            ensurePlaying();
        } else {
            video.pause();
        }
    }

    // Progress bar update + 实时同步 playlistWindow[2].t 为当前播放进度
    // 切换视频源/上滑/下滑时会把这个 t 写入即将离开的位置（见 shiftWindow / loadVideoForIndex），
    // 保证 5 格队列里每一格的 t 永远反映"该视频当时被播放到的时刻"
    setInterval(() => {
        if (videos.length === 0) return;
        // 时长兜底：视频还没 loadedmetadata（duration=NaN）时用列表里的 duration，
        // 否则进度条会整条冻住、拖不动。
        const _mv = videos[activeIndex];
        const _dur = (video.duration && isFinite(video.duration) && video.duration > 0)
            ? video.duration
            : ((_mv && _mv.duration) || 0);
        if (_dur > 0) {
            const pct = video.currentTime / _dur;
            const pctStr = Math.round(pct * 100) + '%';
            infoProgress.textContent = pctStr;
            seekFill.style.width = pctStr;
            seekThumb.style.left = pctStr;
            seekLabel.textContent = fmtClock(video.currentTime) + ' / ' + fmtClock(_dur);
            // 实时保存当前播放进度到 playlistWindow 当前格 (uuid, t)（5 格队列，索引 2 = 当前）
            // ended 后该视频已标记「已看完」，不再把 duration 写回保存进度。
            if (!video._endedClear && playlistWindow.length === WINDOW_SIZE && playlistWindow[2]) {
                const t = video.currentTime;
                if (isFinite(t) && t >= 0) {
                    if (Math.abs((playlistWindow[2].t || 0) - t) >= 0.1) {
                        playlistWindow[2].t = t;
                    }
                }
            }
            // 刷新设置页播放列表条：中央格的 pl-time / pl-bar-fill 跟着 currentTime 走
            updatePlaylistStripActive();
        }
    }, 500);

    // ---------------------------------------------------------------- info
    function updateInfo() {
        if (videos.length === 0) {
            infoName.textContent = '-'; infoSize.textContent = '-';
            infoTime.textContent = '-'; infoProgress.textContent = '0%';
            infoIndex.textContent = '-'; videoCount.textContent = '0';
            return;
        }
        // 当前播放的视频：始终由 playlistWindow[2].uuid 决定（不要直接信任 activeIndex）
        _syncActiveIndexFromWindow();
        const curUuid = playlistWindow[2] && playlistWindow[2].uuid;
        const v = videos.find(x => x.name === curUuid) || videos[activeIndex];
        if (!v) return;
        infoName.textContent = v.name;
        infoSize.textContent = fmtSize(v.size);
        infoTime.textContent = formatTime(v.mtime);
        infoIndex.textContent = (activeIndex + 1) + ' / ' + videos.length;
        videoCount.textContent = videos.length;
    }

    // ---------------------------------------------------------------- page dots
    function buildPageDots() {
        pageDot.innerHTML = '';
        for (let i = 0; i < 3; i++) {
            const span = document.createElement('span');
            if (i === currentPage) span.className = 'on';
            pageDot.appendChild(span);
        }
    }

    // 名称顺序：按「数字感知 + 中文拼音」比较，VisionQuest.S01E10 会排在 E09 之后而不是 E01 之后
    function sortByName(list) {
        try {
            const coll = new Intl.Collator('zh-CN', { numeric: true, sensitivity: 'base' });
            list.sort((a, b) => coll.compare(a.name || '', b.name || ''));
        } catch (err) {
            list.sort((a, b) => (a.name || '').localeCompare(b.name || '', undefined, { numeric: true }));
        }
    }

    // ---------------------------------------------------------------- load
    async function loadFeed() {
        const data = await jsonFetch('/videos');
        let list = data.videos || [];
        // 先按名字排好（/videos 的顺序是目录顺序，不可靠），随机模式再在这基础上打乱
        sortByName(list);
        if (random) shuffle(list);
        videos = list;
        activeIndex = 0;
        positions.clear();
        renderFeeds();
    }

    // ---------------------------------------------------------------- gestures
    // 横向翻页阈值：相对视口 8.75%（最小 60px），视口 1280 时 = 112
    const SWIPE_THRESHOLD = Math.max(60, Math.round(window.innerWidth * 0.0875));
    const DRAG_START = 12;          // 横向拖拽起步距离
    const AXIS_LOCK_DIST = 18;      // 位移超过该值后锁定主轴（斜向滑动防误判）
    const EDGE_ZONE = 60;
    const CLOSE_THRESHOLD = 80;
    const VELOCITY_THRESHOLD = 0.5; // px/ms：快速轻扫豁免横向阈值
    const LONG_PRESS_MS = 500;         // 长按播放区域 500ms：切换播放/暂停
    const SYNTH_MOUSE_GUARD_MS = 700;  // touch 之后浏览器补发的兼容 mouse 事件忽略窗口
    const PAGE_COUNT = 3;

    let swipeStartX = 0, swipeStartY = 0, swipeMoved = false;
    let verticalMoved = false;   // true if user scrolled vertically (skip tap)
    let swipeStartTime = 0;
    let axisLock = null;         // null | 'h' | 'v'：位移超过 AXIS_LOCK_DIST 后锁定主轴
    // Rubber-band resistance at page edges
    function dragOffset(dx) {
        if ((dx < 0 && currentPage < PAGE_COUNT - 1) || (dx > 0 && currentPage > 0)) return dx;
        return dx / 3;
    }

    // Live drag-follow: disable CSS transition so pages track finger 1:1
    function beginDrag(dx) {
        swipeMoved = true;
        pagesEl.style.transition = 'none';
        pagesEl.style.transform = 'translateX(calc(-1 * var(--page) * (100% / 3) + ' + dragOffset(dx) + 'px))';
    }

    // Resolve swipe end -> decide target page, animate back
    function finishSwipe(endX, endY) {
        if (!swipeMoved) return false;  // treat as tap
        const dx = endX - swipeStartX;
        const dy = endY - swipeStartY;
        // 快速轻扫（有意翻页）豁免：位移 ≥ 60% 阈值且速度 > VELOCITY_THRESHOLD 即翻页
        const dt = Math.max(1, Date.now() - swipeStartTime);
        const fast = Math.abs(dx) >= SWIPE_THRESHOLD * 0.6 && Math.abs(dx) / dt > VELOCITY_THRESHOLD;
        if (Math.abs(dx) < SWIPE_THRESHOLD && !fast) {
            pagesEl.style.transition = '';
            pagesEl.style.transform = '';
            updatePlayback();  // 滑动失败也触发播放
            return false;
        }
        const target = Math.max(0, Math.min(PAGE_COUNT - 1, dx < 0 ? currentPage + 1 : currentPage - 1));
        pagesEl.style.transform = '';            // clear inline so CSS var takes effect
        if (target !== currentPage) {
            // 统一走 setPage：记录进度 + 同步 DOM/CSS + 强制恢复播放（页间切换绝不暂停）
            setPage(target);
        }
        pagesEl.style.transition = '';
        return true;
    }

    // ---- Douyin-style vertical paging (finger-follow + snap-back animation) ----
    let vertStartY = 0, vertBaseTop = 0, vertAnim = null;

    function cancelVertAnim() {
        if (vertAnim) { cancelAnimationFrame(vertAnim.raf); vertAnim = null; }
    }

    function easeOutCubic(t) { return 1 - Math.pow(1 - t, 3); }

    // 跟手：视觉中心固定在 MIDDLE_CURRENT_TOP，手指拖动产生视觉偏移
    function vertFollow(dy) {
        const feed = feeds[1];
        if (videos.length === 0) return;
        feed._progScrollUntil = Date.now() + 120;
        feed.scrollTop = vertBaseTop - dy;
    }

    // 松手：dy<0 上滑→下一视频；dy>0 下滑→上一视频
    function vertRelease(dy) {
        const feed = feeds[1];
        const h = Math.max(1, feed.clientHeight);
        if (videos.length === 0) return;
        const moved = Math.abs(dy);
        const dt = Math.max(1, Date.now() - swipeStartTime);
        const vel = dy / dt;   // px/ms
        let delta = 0;
        if (dy < 0 && (moved > h * 0.25 || vel < -0.5)) delta = 1;    // 上滑
        else if (dy > 0 && (moved > h * 0.25 || vel > 0.5)) delta = -1; // 下滑
        if (delta === 0) {
            // 未超过阈值，回弹到中心
            vertAnimateTo(vertBaseTop);
            return;
        }
        const newTop = vertBaseTop - delta * h;
        vertAnimateTo(newTop, delta);
    }

    // 平滑吸附动画：rAF + easeOutCubic，结束时仅做清理（已立即调用 applyIndex 启动翻页）
    function vertAnimateTo(top, delta) {
        const feed = feeds[1];
        cancelVertAnim();
        let from = feed.scrollTop;
        if (Math.abs(from - top) < 1) {
            if (delta) applyIndex(delta);
            return;
        }
        // 立即启动 playlistWindow 切换 + 视频翻页动画（与滚动动画并行）
        if (delta) applyIndex(delta);
        feed.scrollTop = from + (top - from) * 0.02;
        from = feed.scrollTop;
        const dur = 320;   // 320ms + easeOutCubic：起步快收尾缓，跟手感强；太快像跳，太慢像拖泥带水
        feed._progScrollUntil = Date.now() + dur + 120;
        vertAnim = { from, to: top, delta, start: performance.now(), dur, raf: 0 };
        const step = (now) => {
            if (!vertAnim) return;
            const t = Math.min(1, (now - vertAnim.start) / vertAnim.dur);
            const v = easeOutCubic(t);
            feed.scrollTop = vertAnim.from + (vertAnim.to - vertAnim.from) * v;
            if (t < 1) {
                vertAnim.raf = requestAnimationFrame(step);
            } else {
                vertAnim = null;
                feed._progScrollUntil = Date.now() + 120;
                feed.scrollTop = MIDDLE_CURRENT_TOP * feed.clientHeight;
                vertBaseTop = feed.scrollTop;   // 吸附结束后刷新基线，键盘/滚轮可以继续累加
            }
        };
        vertAnim.raf = requestAnimationFrame(step);
    }

    // wheel：上下翻页（deltaY>0 上滑→下一视频，deltaY<0 下滑→上一视频）
    // 走 vertAnimateTo 与 touch/keyboard 同一条吸附动画路径，保证视觉一致
    feeds[1].addEventListener('wheel', (e) => {
        if (playlistWindow.length === 0) return;
        e.preventDefault();
        if (vertAnim) return;
        const dir = e.deltaY > 0 ? 1 : -1;
        const h = Math.max(1, feeds[1].clientHeight);
        vertAnimateTo(vertBaseTop - dir * h, dir);
    }, { passive: false });

    // 播放完成 -> 自动切换到下一个视频（与上滑/滚轮共用同一条吸附动画路径）
    // 第一页为 -3x 倒放：负速率走到开头时浏览器也会触发 ended，此时跳回结尾继续倒放，
    // 保证视频始终处于播放状态（保活机制）。
    video.addEventListener('ended', () => {
        if (videos.length === 0) return;
        if (reverseActive) {
            const dur = video.duration;
            if (isFinite(dur) && dur > 0) {
                try { video.currentTime = Math.max(0, dur - 0.2); } catch (_) {}
            }
            startReverse();
            if (playing) ensurePlaying();
            return;
        }
        // 已播到结尾：清空该视频保存的进度（标记已看完），并阻止后续定时器/切窗
        // 把 currentTime(=duration) 再写回 entry.t；否则下次切回会从末尾恢复、立即再次 ended。
        video._endedClear = true;
        const endedEntry = playlistWindow[2];
        if (endedEntry) endedEntry.t = 0;
        if (endedEntry && endedEntry.uuid) positions.delete(endedEntry.uuid);
        if (vertAnim) return;
        const h = Math.max(1, feeds[1].clientHeight);
        vertAnimateTo(vertBaseTop - h, 1);
    });

    // 切换播放/暂停：点击视频、空格键共用
    function togglePlayPause() {
        if (videos.length === 0) return;
        playing = !playing;
        updatePlayback();
    }

    // Treat tap on a side-panel page as "go back to main"
    // 播放区域手势规则（只在视频区域生效，控件由上面的 return 直接放过）：
    //   - 单击：立即切换一次播放/暂停（不等待、不做双击判定）
    //   - 长按（LONG_PRESS_MS）：由 touchstart / mousedown 里的定时器切换，
    //     松手触发 handleTap 时由 longPressToggle 拦住，不再切换第二次
    //   - 移动（超过 beginDrag 起步距离）：只算拖动/翻页，松手不切换播放/暂停
    function handleTap(e) {
        const target = e.target;
        if (!target || !target.closest) return;
        if (target.closest('.speed-btn') || target.closest('.cancel-btn') ||
            target.closest('.modal') || target.closest('.side-panel') ||
            target.closest('.v-delete') || target.closest('.v-compress') ||
            target.closest('.switch') || target.closest('.upload-opt')) return;

        if (currentPage !== 1) { setPage(1); return; }

        // 长按已经切换过播放状态：松手不再重复切换。
        if (longPressToggle) {
            longPressToggle = false;
            return;
        }
        if (longPressTimer && !longPressMoved) {
            clearTimeout(longPressTimer);
            longPressTimer = null;
        }

        // 手指已经产生横向拖动（swipeMoved，>DRAG_START）：松手不算单击，不切换播放/暂停
        if (swipeMoved) return;

        // 单击：立即切换播放/暂停，不挂定时器、不延迟
        togglePlayPause();
    }

    // ---- Touch ----
    // 手势只对视频播放区域生效（isOnVideo：videoContainer / .video-item / #mainFeed / video）。
    // 设置侧栏（速度、投屏、进度条）、浮层压缩/删除、上传弹窗等控件由 isOnVideo 的排除列表
    // 和 handleTap 的前置判断放过，不拦截它们自己的点击；页面横滑/竖滑仍由 touchmove 的
    // axisLock 处理，手指移动超过 8px 会取消长按定时器。长按播放区域 = 切换播放/暂停。
    function isOnVideo(clientX, clientY) {
        if (currentPage !== 1) return false;
        const el = document.elementFromPoint(clientX, clientY);
        if (!el || !el.closest) return false;
        // .video-item / #mainFeed 是实际可点击的视频区域；控件和侧栏不算。
        if (el.closest('.side-panel, .modal, .video-overlay-btns, .v-delete, .v-compress, .speed-btn, .cancel-btn, .upload-opt, .switch')) return false;
        return !!(el.closest('#videoContainer, .video-item, #mainFeed, .feed, video'));
    }
    let fastSpeed = false;  // 历史：长按 5 倍速期间为 true（长按已改为切换播放/暂停，保留以兼容测试）
    function endFastSpeed() {
        if (!fastSpeed) return;
        fastSpeed = false;
        applyPagePlayback();   // 按当前页恢复正确速率（第一页回到 -3x 倒放）
    }

    viewport.addEventListener('touchstart', (e) => {
        const t = e.touches[0];
        lastTouchTs = Date.now();
        swipeStartX = t.clientX; swipeStartY = t.clientY;
        swipeStartTime = Date.now(); swipeMoved = false;
        verticalMoved = false;
        axisLock = null;
        vertStartY = t.clientY;
        vertBaseTop = feeds[1].scrollTop;
        cancelVertAnim();
        longPressMoved = false;
        longPressToggle = false;
        const onVideo = isOnVideo(t.clientX, t.clientY);
        longPressTimer = setTimeout(() => {
            longPressTimer = null;
            longPressMoved = true;
            if (onVideo) {
                // 长按播放区域 500ms：切换播放/暂停；松手时 handleTap 不再重复切换
                longPressToggle = true;
                togglePlayPause();
            }
        }, LONG_PRESS_MS);

        // Edge hints
        if (swipeStartX < EDGE_ZONE) edgeHintLeft.style.opacity = '1';
        if (swipeStartX > window.innerWidth - EDGE_ZONE) edgeHintRight.style.opacity = '1';
    }, { passive: true });

    viewport.addEventListener('touchmove', (e) => {
        const t = e.touches[0];
        const dx = t.clientX - swipeStartX;
        const dy = t.clientY - swipeStartY;

        // Cancel long-press on any movement
        if (longPressTimer && (Math.abs(dx) > 8 || Math.abs(dy) > 8)) {
            clearTimeout(longPressTimer); longPressTimer = null;
        }

        // 方向锁定：首次显著位移后锁定主轴，后续只响应主轴（斜向/微抖不再误判）
        if (!axisLock && (Math.abs(dx) > AXIS_LOCK_DIST || Math.abs(dy) > AXIS_LOCK_DIST)) {
            axisLock = Math.abs(dx) > Math.abs(dy) ? 'h' : 'v';
        }

        if (axisLock === 'h') {
            if (Math.abs(dx) > DRAG_START) beginDrag(dx);
            edgeHintLeft.style.opacity = '0'; edgeHintRight.style.opacity = '0';
        } else if (axisLock === 'v') {
            verticalMoved = true;
            vertFollow(dy);
            edgeHintLeft.style.opacity = '0'; edgeHintRight.style.opacity = '0';
        }
    }, { passive: true });

    viewport.addEventListener('touchend', (e) => {
        lastTouchTs = Date.now();
        if (longPressTimer) { clearTimeout(longPressTimer); longPressTimer = null; }
        endFastSpeed();  // 松手恢复 1x 倍速（或用户设置的 playbackSpeed）
        const t = e.changedTouches[0];
        edgeHintLeft.style.opacity = '0'; edgeHintRight.style.opacity = '0';
        const dy = t.clientY - vertStartY;
        if (verticalMoved && Math.abs(dy) > 12) {   // 纵向手势松手 → 平滑吸附动画
            vertRelease(dy);
            return;
        }
        const handled = finishSwipe(t.clientX, t.clientY);
        if (!handled && !verticalMoved) handleTap(e);
    }, { passive: true });

    viewport.addEventListener('touchcancel', () => {
        lastTouchTs = Date.now();
        if (longPressTimer) { clearTimeout(longPressTimer); longPressTimer = null; }
        longPressToggle = false;
        endFastSpeed();
    }, { passive: true });

    // ---- Mouse ----
    let mouseDown = false;
    viewport.addEventListener('mousedown', (e) => {
        // 触摸之后浏览器会补发一组兼容 mouse 事件（mousedown/mouseup）；如果照单全收，
        // 同一个手势会被 touch + mouse 各处理一次 → 单击被切换两次（净效果=没切）。
        // 只忽略紧跟 touch 的那一组，桌面鼠标（lastTouchTs 为 0 或已过去很久）不受影响。
        if (Date.now() - lastTouchTs < SYNTH_MOUSE_GUARD_MS) return;
        mouseDown = true;
        swipeStartX = e.clientX; swipeStartY = e.clientY;
        swipeStartTime = Date.now(); swipeMoved = false;
        verticalMoved = false;
        axisLock = null;
        vertStartY = e.clientY;
        vertBaseTop = feeds[1].scrollTop;
        cancelVertAnim();
        longPressToggle = false;
        const onVideo = isOnVideo(e.clientX, e.clientY);
        longPressTimer = setTimeout(() => {
            longPressTimer = null;
            longPressMoved = true;
            if (onVideo) {
                // 长按播放区域 500ms：切换播放/暂停；mouseup 不再重复切换
                longPressToggle = true;
                togglePlayPause();
            }
        }, LONG_PRESS_MS);
    });
    viewport.addEventListener('mousemove', (e) => {
        if (!mouseDown) return;
        const dx = e.clientX - swipeStartX;
        const dy = e.clientY - swipeStartY;
        if (longPressTimer && (Math.abs(dx) > 8 || Math.abs(dy) > 8)) {
            clearTimeout(longPressTimer); longPressTimer = null;
        }
        // 方向锁定（与 touchmove 一致）
        if (!axisLock && (Math.abs(dx) > AXIS_LOCK_DIST || Math.abs(dy) > AXIS_LOCK_DIST)) {
            axisLock = Math.abs(dx) > Math.abs(dy) ? 'h' : 'v';
        }
        if (axisLock === 'h') {
            if (Math.abs(dx) > DRAG_START) beginDrag(dx);
        } else if (axisLock === 'v') {
            verticalMoved = true; vertFollow(dy);
        }
    });
    viewport.addEventListener('mouseup', (e) => {
        // 与 mousedown 同一套过滤：紧跟 touch 的兼容 mouse 事件整组丢弃
        if (Date.now() - lastTouchTs < SYNTH_MOUSE_GUARD_MS) return;
        if (longPressTimer) { clearTimeout(longPressTimer); longPressTimer = null; }
        endFastSpeed();
        if (!mouseDown) return;
        mouseDown = false;
        const dy = e.clientY - vertStartY;
        if (verticalMoved && Math.abs(dy) > 12) {   // 纵向手势松手 → 平滑吸附动画
            vertRelease(dy);
            return;
        }
        if (!finishSwipe(e.clientX, e.clientY) && !verticalMoved) handleTap(e);
    });
    viewport.addEventListener('mouseleave', () => {
        if (longPressTimer) { clearTimeout(longPressTimer); longPressTimer = null; }
        endFastSpeed();
        mouseDown = false;
    });

    // First interaction unlocks audio
    ['pointermove','wheel','scroll','touchmove','keydown'].forEach(ev => {
        document.addEventListener(ev, function first() { updatePlayback(); }, { once: true, passive: true });
    });

    // ---- Keyboard navigation ----
    // ArrowDown/ArrowUp: 三个页面都能切换视频
    //   - 第 1 页（主 feed）：走 vertAnimateTo 平滑吸附 + 视频渐入
    //   - 第 0 页 / 第 2 页（信息页 / 设置页）：直接 applyIndex（无纵向滚动动画，
    //     但播放列表条高亮会自动跟随 .active 状态 + 平滑滚到可视范围）
    // ArrowLeft / ArrowRight: 三页之间切换
    //   - ArrowLeft  = 往第一页（信息页）方向翻：2→1→0
    //   - ArrowRight = 往第三页（设置页）方向翻：0→1→2
    document.addEventListener('keydown', (e) => {
        // 输入控件里忽略（避免与表单交互冲突）
        const t = e.target;
        if (t && (t.tagName === 'INPUT' || t.tagName === 'TEXTAREA' || t.isContentEditable)) return;
        if (e.altKey || e.ctrlKey || e.metaKey) return;

        switch (e.key) {
            case 'ArrowDown':
                if (vertAnim) return;
                e.preventDefault();
                if (currentPage === 1) {
                    vertAnimateTo(vertBaseTop + feeds[1].clientHeight, 1);
                } else {
                    // 第 0 / 2 页：直接切换，无纵向动画
                    applyIndex(1);
                }
                break;
            case 'ArrowUp':
                if (vertAnim) return;
                e.preventDefault();
                if (currentPage === 1) {
                    vertAnimateTo(vertBaseTop - feeds[1].clientHeight, -1);
                } else {
                    applyIndex(-1);
                }
                break;
            case 'ArrowLeft':
                // 左键 = 翻回第一页（信息页）：索引 2→1→0 递减
                if (currentPage <= 0) return;
                e.preventDefault();
                setPage(currentPage - 1);
                break;
            case 'ArrowRight':
                // 右键 = 翻到第三页（设置页）：索引 0→1→2 递增
                if (currentPage >= PAGE_COUNT - 1) return;
                e.preventDefault();
                setPage(currentPage + 1);
                break;
            case ' ':
            case 'Space':
                // 空格 = 播放/暂停（与点击视频共用 togglePlayPause）
                e.preventDefault();
                togglePlayPause();
                break;
        }
    });

    // 把 _pendingSeek 应用到当前源：
    // - duration 未知时返回 false，等后续 durationchange 再判断；
    // - 距结尾不足 RESUME_END_GUARD 秒的保存进度一律回到 0（视为已看完）；
    // - 其余正常中间进度原样 seek，行为不变。
    function applyPendingSeek() {
        const ps = video._pendingSeek;
        if (ps === undefined || !isFinite(ps)) return false;
        const dur = video.duration;
        if (!isFinite(dur) || dur <= 0) return false;   // duration 未知：等 metadata/durationchange
        if (ps <= 0 || ps >= dur - RESUME_END_GUARD) {
            // 顺序模式 / 已看完 / 近结尾：回到 00:00:00
            try { video.currentTime = 0; } catch (_) {}
        } else if (ps < dur - 0.3) {
            try { video.currentTime = ps; } catch (_) {}
        }
        video._pendingSeek = undefined;
        return true;
    }

    // Video metadata: restore pending seek
    video.addEventListener('loadedmetadata', () => {
        if (!applyPendingSeek() && !random) {
            try { video.currentTime = 0; } catch (_) {}
        }
    });
    // 个别源在 loadedmetadata 时 duration 仍为 NaN，等 durationchange 再补做一次
    video.addEventListener('durationchange', () => {
        if (video._pendingSeek !== undefined) applyPendingSeek();
    });

    // 缓冲完成后自动播放（playing=true 时才触发；含自动播放策略静音兜底，绝不停在暂停态）
    video.addEventListener('canplay', () => {
        if (playing && !isNaN(video.duration)) ensurePlaying();
    });

    // ---------------------------------------------------------------- AirPlay 控制
    // 只做两件事：① 把移交开起来；② 手机为主控，把进度/播放状态同步到电视那一路。
    const airplayBtn = document.getElementById('btnAirplay');

    // 移交后的「静默期」：刚接上 AirPlay 的前 10 秒一律不 seek、不改速率。
    // 接收端这时候正在建缓冲，任何一次 currentTime 赋值都会让画面钉死在那一帧。
    let handoffGraceUntil = 0;
    function tvSeek(t, force) {
        if (!tvWireless() || !isFinite(t)) return;
        // force=true 给「用户手动拖进度条」用：这是明确意图，必须立刻同步，
        // 不受静默期/缓冲状态限制；自动纠正才走下面那两道闸。
        if (!force) {
            if (Date.now() < handoffGraceUntil) return;
            if (tvVideo.readyState < 1) return;
        }
        try { tvVideo.currentTime = t; } catch (e) {}
    }
    // 第一页（信息页）是 -3x 倒放：负速率 AirPlay 播不了，且倒放的 currentTime 一直在倒退，
    // 硬同步会表现为「电视原地循环几帧」甚至直接断联。倒放期间只让电视自己正常播，不同步。
    function tvSyncable() {
        return tvWireless() && currentPage !== 0 && video.playbackRate > 0;
    }
    function tvFollow() {
        if (!tvSyncable()) return;
        if (video.paused) { tvVideo.pause(); return; }
        tvVideo.playbackRate = video.playbackRate;
        // 只在偏得离谱（>5 秒）时才 seek：频繁 seek 是 AirPlay 卡顿的主因
        if (Math.abs(tvVideo.currentTime - video.currentTime) > 5) tvSeek(video.currentTime);
        tvVideo.play().catch(() => {});
    }
    video.addEventListener('play', tvFollow);
    video.addEventListener('pause', () => { if (tvWireless()) tvVideo.pause(); });
    video.addEventListener('seeked', () => { if (tvWireless()) tvSeek(video.currentTime, true); });
    video.addEventListener('ratechange', () => {
        if (!tvWireless()) return;
        // 只在正速率时下发；倒放/冻结（0 或负数）一律不碰电视那一路
        if (video.playbackRate > 0) {
            tvVideo.playbackRate = video.playbackRate;
            tvFollow();
        }
    });
    // 全屏兜底：有些 iOS 版本不派发 webkitplaybacktargetstatechange，
    // 靠轮询保证「一旦移交成功就把全屏收掉」，否则用户只能看到黑屏全屏。
    // 1 秒一次就够：太快（原来 500ms）在某些 iOS 上会让画面反复闪。
    setInterval(() => {
        if (tvWireless() && tvVideo.webkitDisplayingFullscreen) exitTvFullscreen();
    }, 1000);

    // 漂移纠正：手机是主控，每 5 秒比一次。
    // 阈值从 0.5 秒放宽到 3 秒、频率从 2 秒降到 5 秒——每次 seek 在 AirPlay 上
    // 都是一次重缓冲，之前就是它把投送搞成「一顿一顿」的。
    setInterval(() => {
        if (tvSyncable() && Math.abs(tvVideo.currentTime - video.currentTime) > 3) {
            tvSeek(video.currentTime);
        }
    }, 5000);

    if (airplayBtn) {
        const castTvBtn = document.getElementById('btnCastTv');

        // 行只在有按钮可见时显示（既没电视也没 AirPlay 就整行藏掉）
        function syncCastRow() {
            const airplayOn = airplayBtn.style.display !== 'none';
            const tvOn = castTvBtn ? castTvBtn.style.display !== 'none' : false;
            const row = document.getElementById('castRow');
            if (row) row.style.display = (airplayOn || tvOn) ? '' : 'none';
        }

        // 「投屏到电视」按钮始终显示：电视不在线时变暗，点一下给出原因，
        // 否则用户会以为功能消失。走 OCS 自己的 /api/cast 通道，不依赖 Cast/AirPlay，也没有子网限制。
        function currentCastFile() {
            _syncActiveIndexFromWindow();
            const cur = playlistWindow && playlistWindow[2] && playlistWindow[2].uuid;
            if (cur) return cur;
            const v = videos[activeIndex];
            return v ? v.name : '';
        }

        function hintCast(text, ms) {
            castHint = text;
            castHintUntil = Date.now() + ms;
            paintCastBtn();
            setTimeout(() => {
                if (Date.now() >= castHintUntil) {
                    castHint = '';
                    paintCastBtn();
                }
            }, ms + 30);
        }

        function paintCastBtn() {
            castTvBtn.style.display = '';
            // 投屏中是持续状态：一直高亮，和 AirPlay 那种一次性按钮区分开
            castTvBtn.classList.toggle('active', castOn);
            castTvBtn.style.opacity = (tvOnline || castOn) ? '' : '0.4';
            if (castSwitching) castTvBtn.textContent = '切换中…';
            else if (castBusy) castTvBtn.textContent = '投屏中…';
            else if (castHint && Date.now() < castHintUntil) castTvBtn.textContent = castHint;
            else castTvBtn.textContent = castOn ? '已投屏' : '投屏到电视';
            castTvBtn.title = tvOnline
                ? ('投到 ' + (tvAddr || '电视') + (castOn ? '（切换视频会跟着投）' : ''))
                : '找不到电视：没开机、不在同一网络，或者没装 ocs-tv';
        }

        async function refreshCastStatus() {
            if (!castTvBtn) return;
            try {
                const r = await fetch('/api/cast/status', { cache: 'no-store' });
                const d = await r.json();
                tvOnline = !!d.tv_online;
                tvAddr = d.tv_ip || '';
                if (!d.forwarded_to_ocs) {
                    if (d.epoch) castEpoch = String(d.epoch);
                    if (Number.isFinite(Number(d.seq))) castSeq = Number(d.seq);
                }
            } catch (err) {
                tvOnline = false;
                tvAddr = '';
            }
            paintCastBtn();
            syncCastRow();
        }

        /**
         * 发一次投屏指令；waitAck=true 时再等电视回执（播放器拿到第一帧才 ack）。
         * 带 seq/epoch：服务端只认当前状态；返回值 stale=true 表示这次请求已过期。
         */
        async function sendCast(file, waitAck) {
            const gen = castGen;
            const body = { file };
            if (castSeq) body.seq = castSeq;
            if (castEpoch) body.epoch = castEpoch;
            let d = null;
            try {
                const r = await fetch('/api/cast', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(body),
                });
                d = await r.json().catch(() => null);
                if (!r.ok) {
                    if (r.status === 409 && d && d.epoch) {
                        castEpoch = String(d.epoch);
                        castSeq = Number(d.seq) || 0;
                    }
                    return { ok: false, pushed: false, stale: r.status === 409, seq: d && d.seq, epoch: d && d.epoch };
                }
            } catch (err) {
                return { ok: false, pushed: false };
            }
            // 「旧请求返回 seq 过期就丢弃」：不是最新一代的直接丢
            if (gen !== castGen) return { ok: false, pushed: false, stale: true };
            if (!d) return { ok: false, pushed: false };
            // 转发到 OCS 的实例：seq/epoch 属于远端，不能拿来校验本实例；local_seq 才是本实例状态
            const forwarded = !!d.forwarded_to_ocs;
            if (forwarded) {
                if (d.local_epoch) castEpoch = String(d.local_epoch);
                if (Number(d.local_seq)) castSeq = Number(d.local_seq);
            } else {
                if (d.epoch) castEpoch = String(d.epoch);
                if (Number(d.seq)) castSeq = Number(d.seq);
            }
            const seq = Number(d.seq) || 0;
            const pushed = d.pushed !== false || !!d.reverse_ws || !!d.forwarded_to_ocs;
            if (!waitAck || !seq) return { ok: true, pushed, seq, epoch: castEpoch };
            if (!pushed) return { ok: false, pushed: false, seq, epoch: castEpoch };
            // 大文件（几十 MB）电视要先缓冲才吐第一帧，8 秒不够，给 20 秒
            const deadline = Date.now() + 20000;
            while (Date.now() < deadline) {
                if (gen !== castGen) return { ok: false, pushed: true, stale: true, seq, epoch: castEpoch };
                if (castAbort) return { ok: false, pushed: true, seq, epoch: castEpoch };
                await new Promise((res) => setTimeout(res, 700));
                try {
                    const s = await (await fetch('/api/cast/status', { cache: 'no-store' })).json();
                    if (!s.forwarded_to_ocs && s.epoch) castEpoch = String(s.epoch);
                    if (Number(s.seq) > seq) return { ok: false, pushed: true, stale: true, seq, epoch: castEpoch };
                    if (Number(s.acked) >= seq) return { ok: true, pushed: true, seq, epoch: castEpoch };
                } catch (err) {}
            }
            return { ok: false, pushed: true, seq, epoch: castEpoch };
        }

        // 切换 ready 后补一次最后 seek；正常同步仍由 castSyncTick 每 0.5 秒对齐。
        async function castSendCtlAt(pos, paused, rate) {
            if (!castOn) return;
            const payload = {
                pos: Number(pos) || 0,
                paused: (typeof paused === 'boolean') ? paused : !!(video && video.paused),
                rate: (typeof rate === 'number') ? rate : ((video && video.playbackRate > 0.1) ? video.playbackRate : 0),
            };
            if (castSeq) payload.seq = castSeq;
            if (castEpoch) payload.epoch = castEpoch;
            castCtlLast = { pos: payload.pos, paused: payload.paused, rate: payload.rate };
            try {
                const r = await fetch('/api/cast/ctl', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(payload),
                    cache: 'no-store',
                });
                if (r.status === 409) {
                    // 旧 seq/epoch：直接丢弃，不打断当前切换
                    const s = await (await fetch('/api/cast/status', { cache: 'no-store' })).json().catch(() => null);
                    if (s && !s.forwarded_to_ocs) {
                        if (s.epoch) castEpoch = String(s.epoch);
                        if (Number(s.seq)) castSeq = Number(s.seq);
                    }
                }
            } catch (err) {}
        }

        // 换视频后把新视频推过去。连点 A/B/C 只发最后一次（400ms 防抖）。
        castFollowHook = function () {
            if (!castOn) return;
            const now = currentCastFile();
            if (!now) return;
            if (now === castFile && !castInFlight) {
                castSwitchPending = '';
                castSwitching = false;
                paintCastBtn();
                return;
            }
            castSwitchPending = now;   // 新点击只更新 pending，绝不并发发请求
            castSwitching = true;
            paintCastBtn();
            if (castInFlight) return;  // 切换中：等这一轮结束再追最后目标
            clearTimeout(castFollowTimer);
            castFollowTimer = setTimeout(castFireSwitch, 400);
        };

        async function castFireSwitch() {
            if (!castOn) {
                castSwitching = false;
                paintCastBtn();
                return;
            }
            const target = castSwitchPending;
            if (!target) {
                castSwitching = false;
                paintCastBtn();
                return;
            }
            if (target === castFile && !castInFlight) {
                castSwitchPending = '';
                castSwitching = false;
                paintCastBtn();
                return;
            }
            castInFlight = true;
            castSwitching = true;
            const gen = ++castGen;              // 新一代：旧响应一律丢弃
            // 只记最后目标 pos；真正 seek 等新视频 ready 后补一次
            const entry = playlistWindow && playlistWindow[2];
            castSwitchPos = (entry && typeof entry.t === 'number' && isFinite(entry.t))
                ? entry.t
                : ((video && isFinite(video.currentTime)) ? video.currentTime : 0);
            castSyncStop();                     // 切换期间前端不连续发 ctl
            paintCastBtn();
            const res = await sendCast(target, true);
            castInFlight = false;
            if (gen !== castGen || castAbort) return;   // 旧请求返回：丢弃
            if (res.stale) {
                castSwitching = false;
                castSwitchPending = '';
                hintCast('服务器已切换，请重试', 3000);
                paintCastBtn();
                return;
            }
            if (res.ok || res.pushed) {
                castFile = target;
                castCtlLast = { pos: -1, paused: null, rate: -1 };
                // 新视频 ready：只补一次最后 seek（不连续发 ctl）
                const livePos = (video && isFinite(video.currentTime) && video.currentTime > 0)
                    ? video.currentTime : castSwitchPos;
                await castSendCtlAt(livePos);
                castOn = true;
                castSyncStart();
            } else {
                castOn = false;
                castFile = '';
                castSwitchPending = '';
                hintCast(res.pushed ? '电视没响应' : '电视不在线', 4000);
            }
            castSwitching = false;
            // 切换中又点了别的：只追最后一次
            if (castOn && castSwitchPending && castSwitchPending !== castFile) {
                castSchedulePendingSwitch();
            } else {
                castSwitchPending = '';
                paintCastBtn();
            }
        }

        function castSchedulePendingSwitch() {
            castSwitching = true;
            paintCastBtn();
            clearTimeout(castFollowTimer);
            castFollowTimer = setTimeout(castFireSwitch, 120);
        }

        // ---- 投屏同步：手机当遥控器，进度/暂停/倍速每 0.5 秒对齐一次 ----
        // 网页是 https、电视是 http，浏览器直连会被混合内容拦掉，所以走本服务器的 /api/cast/ctl 中转。
        function castSyncTick() {
            if (!castOn) {
                castSyncStop();
                return;
            }
            if (castSwitching || castInFlight) return;  // 切换中暂停 ctl，只记最后目标
            const v = video;
            if (!v) return;
            // 倒放（第一页 -3x）电视放不了，这一拍不推倍速，只跟着暂停/进度
            const rate = v.playbackRate > 0.1 ? v.playbackRate : 0;
            const paused = !!v.paused;
            const pos = v.currentTime || 0;
            const last = castCtlLast;
            if (last.paused === paused
                && Math.abs(rate - last.rate) < 0.05
                && Math.abs(pos - last.pos) < 0.75) {
                return;
            }
            castCtlLast = { pos, paused, rate };
            const payload = { pos, paused, rate };
            if (castSeq) payload.seq = castSeq;
            if (castEpoch) payload.epoch = castEpoch;
            fetch('/api/cast/ctl', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(payload),
                cache: 'no-store',
            }).then(async (r) => {
                if (r.status === 409) {
                    // 旧 seq/epoch：丢弃并同步到服务端当前状态
                    const s = await (await fetch('/api/cast/status', { cache: 'no-store' })).json().catch(() => null);
                    if (s && !s.forwarded_to_ocs) {
                        if (s.epoch) castEpoch = String(s.epoch);
                        if (Number(s.seq)) castSeq = Number(s.seq);
                    }
                }
            }).catch(() => {});
        }

        function castSyncStart() {
            if (castSyncTimer) return;
            castSyncTimer = setInterval(castSyncTick, 500);
            castSyncTick();
        }

        function castSyncStop() {
            if (castSyncTimer) {
                clearInterval(castSyncTimer);
                castSyncTimer = 0;
            }
        }

        if (castTvBtn) {
            castTvBtn.addEventListener('click', async (e) => {
                e.stopPropagation();
                const castLabel = castTvBtn.textContent.trim();
                if (castOn || castBusy || castSwitching || castLabel === '已投屏'
                    || castLabel === '投屏中…' || castLabel === '切换中…') {
                    // 只要已经进入投屏/切换态，再点就必须发停止；不能因为 in-flight 把停止吞掉。
                    castAbort = true;
                    castGen++;
                    clearTimeout(castFollowTimer);
                    castSwitchPending = '';
                    castSwitching = false;
                    castBusy = false;
                    castOn = false;
                    castFile = '';
                    castSyncStop();
                    paintCastBtn();
                    await sendCast('', false);
                    castAbort = false;
                    return;
                }
                const want = currentCastFile();
                if (!want) return;
                castBusy = true;
                castAbort = false;
                paintCastBtn();
                // 状态缓存可能落后（刚重建 / 电视刚换服务器）：仍然发一次 /api/cast，
                // 由服务端强制探测；pushed=false 再提示不在线，不让状态挡住真正的投屏。
                const res = await sendCast(want, true);
                castBusy = false;
                if (castAbort) {
                    castAbort = false;
                    paintCastBtn();
                    return;
                }
                if (res.ok || res.pushed) {
                    castOn = true;
                    castFile = want;
                    castCtlLast = { pos: -1, paused: null, rate: -1 };
                    castSyncStart();
                    if (!res.ok) hintCast('已发送，等待电视', 3000);
                } else {
                    hintCast('电视不在线', 4000);
                    refreshCastStatus();
                }
                paintCastBtn();
            });
        }
        refreshCastStatus();
        setInterval(refreshCastStatus, 5000);

        // ---- 无线显示（Miracast）----
        // 只能「打开电视自带的投屏接收界面」：Miracast 走 Wi-Fi Direct，手机和电视
        // 得在同一房间直连，服务器代替不了连接，所以先讲清楚，再去点电视上的入口。
        const wirelessBtn = document.getElementById('btnWireless');
        let wirelessTimer = 0;
        function wirelessLabel(text, ms) {
            if (!wirelessBtn) return;
            wirelessBtn.textContent = text;
            clearTimeout(wirelessTimer);
            wirelessTimer = setTimeout(() => {
                wirelessBtn.textContent = '无线显示';
                wirelessBtn.style.opacity = '';
            }, ms);
        }
        if (wirelessBtn) {
            wirelessBtn.addEventListener('click', async (e) => {
                e.stopPropagation();
                wirelessBtn.style.opacity = '0.6';
                wirelessLabel('手机需在同一房间用系统投屏', 2400);
                // 先让提示留在屏幕上，再发指令；否则用户只看到电视动了，不知道手机要做什么
                await new Promise((res) => setTimeout(res, 1200));
                try {
                    const r = await fetch('/api/cast/wireless-display', { method: 'POST', cache: 'no-store' });
                    const d = await r.json();
                    if (d.ok) wirelessLabel('电视已打开投屏', 3000);
                    else if (d.error === 'no tv') wirelessLabel('电视不在线', 3000);
                    else wirelessLabel('电视没有投屏入口', 3500);
                } catch (err) {
                    wirelessLabel('请求失败', 3000);
                }
            });
        }

        if (!NATIVE_HLS) {
            // 非 Safari 没有 AirPlay：只藏 AirPlay 按钮，整行由 syncCastRow 决定
            airplayBtn.style.display = 'none';
            syncCastRow();
        } else {
            const IS_IOS = /iPad|iPhone|iPod/.test(navigator.userAgent) ||
                (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
            airplayBtn.addEventListener('click', (e) => {
                e.stopPropagation();
                e.preventDefault();
                // 老版本 Safari 仍然认这个 picker；新版本它是空操作，靠下面的原生控制条兜底。
                if (typeof tvVideo.webkitShowPlaybackTargetPicker === 'function') {
                    try { tvVideo.webkitShowPlaybackTargetPicker(); } catch (err) {}
                }
                // 必须在同一个用户手势里同步调用，setTimeout 会丢掉手势导致进不了全屏。
                if (IS_IOS && !tvWireless()) {
                    tvVideo.controls = true;
                    // 先把 tv 那路播起来：否则进全屏后会是一块黑屏，用户以为坏了
                    try { tvVideo.currentTime = video.currentTime; } catch (err) {}
                    tvVideo.play().catch(() => {});
                    try { tvVideo.webkitEnterFullscreen && tvVideo.webkitEnterFullscreen(); } catch (err) {}
                }
            });
            tvVideo.addEventListener('webkitplaybacktargetstatechange', () => {
                const on = tvWireless();
                airplayBtn.classList.toggle('active', on);
                if (on) {
                    video.muted = true;          // 避免电视和手机双声道
                    // 移交瞬间：设 10 秒静默期，并且这一次定位要在「开始静默期之前」做掉。
                    // 顺序很重要——先对齐再静默，否则刚接上就被自己的 seek 钉住画面。
                    try { tvVideo.currentTime = video.currentTime; } catch (e) {}
                    handoffGraceUntil = Date.now() + 10000;
                    // 速率放在静默期之后单独下发：接上的一瞬间同时改速率，部分接收端会直接停帧
                    const targetRate = video.playbackRate;
                    setTimeout(() => {
                        if (!tvWireless()) return;
                        try { tvVideo.playbackRate = targetRate; } catch (e) {}
                        tvVideo.play().catch(() => {});
                    }, 12000);
                    tvVideo.play().catch(() => {});
                    // 移交成功就收起原生全屏，回到页面（手机看主画面）
                    exitTvFullscreen();
                    setTimeout(exitTvFullscreen, 300);
                    setTimeout(exitTvFullscreen, 1200);
                } else {
                    video.muted = false;
                }
            });
            tvVideo.addEventListener('webkitendfullscreen', () => {
                tvVideo.controls = false;
                if (!tvWireless()) tvVideo.pause();   // 没移交成功就别让第二路继续跑
            });
        }
    }

    // Seek bar drag (touch + mouse)
    let seekDragging = false;

    function doSeek(clientX) {
        if (videos.length === 0 || !seekTrack) return;
        const rect = seekTrack.getBoundingClientRect();
        const ratio = Math.max(0, Math.min(1, (clientX - rect.left) / rect.width));
        const _mv = videos[activeIndex];
        const _dur = (video.duration && isFinite(video.duration) && video.duration > 0)
            ? video.duration
            : ((_mv && _mv.duration) || 0);
        if (_dur > 0) {
            video.currentTime = ratio * _dur;
            tvSeek(ratio * _dur, true);   // 用户拖进度条：强制同步，不受静默期限制
        }
    }

    seekTrack && seekTrack.addEventListener('touchstart', (e) => {
        seekDragging = true;
        doSeek(e.touches[0].clientX);
        e.stopPropagation();
    }, { passive: true });
    seekTrack && seekTrack.addEventListener('touchmove', (e) => {
        if (seekDragging) { doSeek(e.touches[0].clientX); e.stopPropagation(); }
    }, { passive: true });
    seekTrack && seekTrack.addEventListener('touchend', () => { seekDragging = false; }, { passive: true });
    seekTrack && seekTrack.addEventListener('mousedown', (e) => {
        seekDragging = true;
        doSeek(e.clientX);
        e.stopPropagation();
    });
    document.addEventListener('mousemove', (e) => { if (seekDragging) doSeek(e.clientX); });
    document.addEventListener('mouseup', () => { seekDragging = false; });

    // Speed selector — applies to main feed (page 1) and settings (page 2)
    speedOptions.addEventListener('click', (e) => {
        const btn = e.target.closest('.speed-btn');
        if (!btn) return;
        playbackSpeed = parseFloat(btn.dataset.speed);
        speedOptions.querySelectorAll('.speed-btn').forEach(b => b.classList.remove('active'));
        btn.classList.add('active');
        if (currentPage === 1 || currentPage === 2) { video.playbackRate = playbackSpeed; }
        if (tvWireless()) tvVideo.playbackRate = playbackSpeed;
    });

    // Overlay buttons (only shown on settings page)
    overlayCompress.addEventListener('click', async (e) => {
        e.stopPropagation();
        if (videos.length === 0) return;
        const v = videos[activeIndex];
        if (!confirm('压缩 ' + v.name + ' ？\n将转为 H.264/MP4，体积更小、播放更流畅。')) return;
        overlayCompress.disabled = true; overlayCompress.textContent = '压缩中…';
        try {
            const r = await jsonFetch('/compress/' + encodeURIComponent(v.name), { method: 'POST' });
            alert(r.skipped ? '无需压缩（' + fmtSize(r.before) + '）。' : '压缩完成：' + fmtSize(r.before) + ' → ' + fmtSize(r.after) + '，节省 ' + r.savedPct + '%。');
            await loadFeed();
        } catch (err) { alert('压缩失败：' + err.message); overlayCompress.disabled = false; overlayCompress.textContent = '压缩'; }
    });

    // 删除「当前正在播放的视频」：原视频文件 + 其 HLS 分片目录（服务端 DELETE 一并清理）
    // 使用位置：播放器浮层「删除」按钮、设置页头部「删除」按钮（替换原「设置」二字）
    async function deleteCurrentVideo(triggerEl) {
        if (videos.length === 0) return;
        const v = videos[activeIndex];
        if (!v) return;
        if (!confirm('删除「' + v.name + '」及其 HLS 分片？')) return;
        if (triggerEl) triggerEl.disabled = true;
        try {
            // 走 obsFetch：先试 __OCS_CFG__.hosts[0]（宿主本地），不可达再回退下一个（对外域名）
            // 注意：v.url 是播放路径（/obs/xxx.mp4，GET 路由），删除必须用 /{文件名}
            const res = await obsFetch('/' + encodeURIComponent(v.name), { method: 'DELETE' });
            if (!res.ok && res.status !== 404) throw new Error('HTTP ' + res.status);
            await loadFeed();
        } catch (err) {
            alert('删除失败：' + err.message);
        } finally {
            if (triggerEl) triggerEl.disabled = false;
        }
    }

    overlayDelete.addEventListener('click', async (e) => {
        e.stopPropagation();
        await deleteCurrentVideo(overlayDelete);
    });

    // 设置页头部的「删除」按钮
    btnDeleteCurrent.addEventListener('click', async (e) => {
        e.stopPropagation();
        await deleteCurrentVideo(btnDeleteCurrent);
    });

    window.addEventListener('resize', () => {
        feeds.forEach(f => { if (videos.length) scrollToIndex(f, activeIndex); });
    });

    // ---------------------------------------------------------------- upload
    // 上传队列：支持多文件串行上传
    let uploadQueue = [];
    let uploadCurrent = null;

    // 分片 sha256（hex）。http 域名等非安全上下文下 crypto.subtle 不存在，统一用纯 JS 实现。
    async function sha256HexOfBlob(blob) {
        const ctx = createSha256();
        const SLICE = 2 * 1024 * 1024;   // 2MB 一片读入，避免整个分片常驻内存
        for (let off = 0; off < blob.size; off += SLICE) {
            const buf = await blob.slice(off, Math.min(off + SLICE, blob.size)).arrayBuffer();
            ctx.update(new Uint8Array(buf));
        }
        return ctx.digestHex();
    }
    // 各分片 sha256（hex）顺序拼接后再取一次 sha256，得到整文件指纹；
    // 必须与服务端 chunk_fingerprint 算法一致，否则秒传/合并校验不过。
    async function computeChunkHashes(file, chunkSize, totalChunks, onProgress) {
        const hashes = new Array(totalChunks);
        for (let i = 0; i < totalChunks; i++) {
            hashes[i] = await sha256HexOfBlob(file.slice(i * chunkSize, Math.min((i + 1) * chunkSize, file.size)));
            if (onProgress) onProgress(Math.round((i + 1) / totalChunks * 100));
        }
        return hashes;
    }
    async function fileFingerprint(chunkHashes) {
        const ctx = createSha256();
        ctx.update(new TextEncoder().encode(chunkHashes.join('')));
        return ctx.digestHex();
    }

    // 分片上传：/upload/init + /upload/chunk + /upload/complete（与主页 / 的客户端协议一致）
    //  - 参数用服务端约定的 snake_case（chunk_size/total_chunks/hash_algo）
    //  - 每个分片带 X-Chunk-SHA256，服务端逐片校验
    //  - 合并请求带完整 body
    //  - 网络错误也重试（原先只对非 201 重试，单次抖动即整文件失败）
    //  - currentAbort 可能为 null（拖拽/队列路径未设置），此处做空值保护
    async function uploadOneFile(file) {
        const totalChunks = Math.ceil(file.size / CHUNK_SIZE) || 1;
        const hashAlgo = 'sha256';
        const signal = currentAbort ? currentAbort.signal : undefined;
        let pct = 0;

        progressArea.classList.remove('hidden');
        progressTitle.textContent = file.name;
        progressFill.style.width = '0%'; progressText.textContent = '0%';

        try {
            progressText.textContent = '计算文件哈希…';
            const chunkHashes = await computeChunkHashes(file, CHUNK_SIZE, totalChunks, (p) => {
                const hp = Math.round(p * 0.05);
                if (hp !== pct) { pct = hp; progressText.textContent = '哈希 ' + hp + '%'; }
            });
            const hash = await fileFingerprint(chunkHashes);

            progressText.textContent = '正在连接…';
            const init = await jsonFetch('/upload/init', {
                method: 'POST', headers: {'Content-Type':'application/json'},
                body: JSON.stringify({filename:file.name, size:file.size, hash_algo:hashAlgo, hash, chunk_size:CHUNK_SIZE, total_chunks:totalChunks}),
                signal
            });
            if (init.skip) {
                progressFill.style.width='100%'; progressText.textContent='100%  秒传成功！';
                await sleep(800); return;
            }
            const { uploadId, uploaded = [] } = init;
            const uploadedSet = new Set(uploaded);
            const remaining = [];
            for (let i = 0; i < totalChunks; i++) if (!uploadedSet.has(i)) remaining.push(i);

            let done = 0, next = 0;
            const worker = async () => {
                while (true) {
                    const k = next++;
                    if (k >= remaining.length) return;
                    const idx = remaining[k];
                    const start = idx * CHUNK_SIZE;
                    const end = Math.min(start + CHUNK_SIZE, file.size);
                    let ok = false;
                    for (let attempt = 0; attempt < 3 && !ok; attempt++) {
                        try {
                            const r = await obsFetch('/upload/chunk/' + encodeURIComponent(uploadId) + '/' + idx, {
                                method: 'PUT',
                                headers: { 'X-Chunk-SHA256': chunkHashes[idx] },
                                body: file.slice(start, end),
                                signal
                            });
                            ok = (r.status === 201);
                        } catch (e) {
                            if (e && e.name === 'AbortError') throw e;
                            // 网络/跨域异常同样进入下一次重试，避免整文件因单次抖动失败
                        }
                    }
                    if (!ok) throw new Error('分片上传失败: ' + idx);
                    done++;
                    const uploadPct = Math.round((done / remaining.length) * 90) + 5;
                    progressText.textContent = '上传中 ' + uploadPct + '%  (' + done + '/' + remaining.length + ' 分片)';
                    progressFill.style.width = uploadPct + '%';
                }
            };
            const workers = [];
            for (let w = 0; w < Math.min(UPLOAD_CONCURRENCY, remaining.length); w++) workers.push(worker());
            await Promise.all(workers);

            progressText.textContent='完成中…'; progressFill.style.width='98%';
            await jsonFetch('/upload/complete/' + encodeURIComponent(uploadId), {
                method: 'POST', headers: {'Content-Type':'application/json'},
                body: JSON.stringify({filename:file.name, size:file.size, total_chunks:totalChunks, chunk_size:CHUNK_SIZE, hash_algo:hashAlgo, hash}),
                signal
            });
            progressFill.style.width='100%'; progressText.textContent='完成！';
            await sleep(500);
        } catch (err) {
            if (err.name === 'AbortError') progressText.textContent = '已取消';
            else { progressText.textContent = '失败: ' + err.message; alert('上传失败：' + err.message); }
            throw err;
        }
    }

    async function processUploadQueue() {
        if (uploadCurrent || uploadQueue.length === 0) return;
        uploadCurrent = uploadQueue.shift();
        progressArea.classList.remove('hidden');
        try {
            await uploadOneFile(uploadCurrent);
        } catch (err) {
            // 错误已在 uploadOneFile 中处理
        }
        uploadCurrent = null;
        if (uploadQueue.length > 0) {
            // 继续下一个
            progressText.textContent = '下一个文件…';
            await sleep(300);
            await processUploadQueue();
        } else {
            uploadModal.classList.add('hidden');
            await loadFeed();
        }
    }

    function queueFiles(files) {
        const skipped = [];
        for (const f of files) {
            const isVideo = (f.type && f.type.startsWith('video/')) ||
                /\.(mp4|mkv|mov|webm|avi|m4v|ts|flv|wmv)$/i.test(f.name || '');
            if (!isVideo) { skipped.push(f.name || '(未命名文件)'); continue; }
            uploadQueue.push(f);
        }
        if (skipped.length) {
            progressArea.classList.remove('hidden');
            progressTitle.textContent = '仅支持视频文件';
            progressText.textContent = '已忽略：' + skipped.join('、');
        }
        if (!uploadCurrent && uploadQueue.length > 0) processUploadQueue();
    }

    async function compressVideo(file, onProgress) {
        return new Promise((resolve, reject) => {
            const v = document.createElement('video'); v.muted = true; v.preload = 'auto';
            const url = URL.createObjectURL(file);
            let chunks = [];
            v.onloadedmetadata = () => {
                const c = document.createElement('canvas');
                c.width = v.videoWidth || 1280; c.height = v.videoHeight || 720;
                const ctx = c.getContext('2d');
                const stream = c.captureStream(30);
                const mr = new MediaRecorder(stream, {mimeType:'video/webm;codecs=vp9', videoBitsPerSecond:3000000});
                mr.ondataavailable = e => { if (e.data && e.data.size > 0) chunks.push(e.data); };
                mr.onstop = () => { const blob = new Blob(chunks, {type:'video/webm'}); URL.revokeObjectURL(url); resolve(new File([blob], file.name.replace(/\.[^.]+$/, '.webm'), {type:'video/webm'})); };
                v.onerror = () => { URL.revokeObjectURL(url); reject(new Error('视频解码失败')); };
                v.play(); mr.start(100);
                const draw = () => { if (mr.state === 'recording') { ctx.drawImage(v,0,0,c.width,c.height); if (onProgress && v.duration) onProgress(Math.round(v.currentTime/v.duration*100)); requestAnimationFrame(draw); } };
                v.onended = () => { if (mr.state === 'recording') mr.stop(); };
                draw();
            };
            v.onerror = () => { URL.revokeObjectURL(url); reject(new Error('无法加载视频')); };
            v.src = url;
        });
    }

    cancelBtn.addEventListener('click', () => {
        if (currentAbort) { currentAbort.abort(); currentAbort = null; }
        uploadQueue = [];
        uploadCurrent = null;
        uploadModal.classList.add('hidden');
    });
    // Floating upload button (right edge) — open upload modal without long-press
    if (fabUpload) {
        let fabDown = false;
        let fabMoved = false;
        const onFabClick = (e) => { e.stopPropagation(); uploadModal.classList.remove('hidden'); };
        fabUpload.addEventListener('click', onFabClick);
        // Don't trigger panel swipe when tapping the FAB
        fabUpload.addEventListener('touchstart', (e) => { fabDown = true; fabMoved = false; e.stopPropagation(); }, { passive: true });
        fabUpload.addEventListener('touchmove', (e) => { fabMoved = true; e.stopPropagation(); }, { passive: true });
        fabUpload.addEventListener('touchend', (e) => { if (fabDown && !fabMoved) { e.preventDefault(); e.stopPropagation(); onFabClick(e); } fabDown = false; });
        fabUpload.addEventListener('mousedown', (e) => e.stopPropagation());
    }
    dropZone.addEventListener('click', () => fileInput.click());
    dropZone.addEventListener('dragover', e => { e.preventDefault(); dropZone.classList.add('dragover'); });
    dropZone.addEventListener('dragleave', () => dropZone.classList.remove('dragover'));
    dropZone.addEventListener('drop', e => { e.preventDefault(); dropZone.classList.remove('dragover'); queueFiles(e.dataTransfer.files); });
    fileInput.addEventListener('change', () => { queueFiles(fileInput.files); fileInput.value = ''; });

    // Ctrl+V：剪贴板含文件/图片时直接进入上传队列；纯文本不拦截，
    // 长按播放/暂停、页面选中逻辑保持原样。文件夹粘贴不在 /video 平铺，
    // 明确提示改用主页拖拽/「上传文件夹」，避免丢失目录结构。
    document.addEventListener('paste', function (e) {
        const cb = e && (e.clipboardData || window.clipboardData);
        if (!cb) return;
        const files = [];
        let hasFile = false, hasDir = false;
        if (cb.items) {
            for (let i = 0; i < cb.items.length; i++) {
                const it = cb.items[i];
                if (!it || it.kind !== 'file') continue;
                hasFile = true;
                let ent = null;
                try { ent = it.webkitGetAsEntry ? it.webkitGetAsEntry() : null; } catch (err) { ent = null; }
                if (ent && ent.isDirectory) hasDir = true;
            }
        }
        if (cb.files && cb.files.length) {
            hasFile = true;
            for (let i = 0; i < cb.files.length; i++) files.push(cb.files[i]);
        }
        if (!hasFile) return;   // 纯文本：交给浏览器默认行为
        e.preventDefault();
        e.stopPropagation();
        uploadModal.classList.remove('hidden');
        if (hasDir) {
            progressArea.classList.remove('hidden');
            progressTitle.textContent = '不支持粘贴文件夹';
            progressText.textContent = '文件夹请拖拽到主页上传区，或用主页「上传文件夹」保留目录结构';
            return;
        }
        if (files.length === 0 && cb.items) {
            for (let i = 0; i < cb.items.length; i++) {
                const it = cb.items[i];
                if (it && it.kind === 'file' && typeof it.getAsFile === 'function') {
                    const f = it.getAsFile();
                    if (f) files.push(f);
                }
            }
        }
        queueFiles(files);
    }, true);

    // 单文件上传（保留兼容性，用于压缩后上传）
    async function uploadFile(file) {
        if (currentAbort) { currentAbort.abort(); currentAbort = null; }
        currentAbort = new AbortController();
        progressArea.classList.remove('hidden');
        await uploadOneFile(file);
        currentAbort = null;
    }

    async function handleUploadFile(file) {
        const cb = document.getElementById('compressBeforeUpload').checked;
        if (cb) {
            try {
                progressArea.classList.remove('hidden'); progressTitle.textContent = '压缩 ' + file.name + ' …';
                progressFill.style.width='0%'; progressText.textContent='0%';
                const c = await compressVideo(file, p => { progressText.textContent='压缩中 '+p+'%'; progressFill.style.width=Math.round(p*0.7)+'%'; });
                progressText.textContent='压缩完成，上传中…'; progressFill.style.width='70%';
                await uploadOneFile(c);
            } catch (err) { alert('压缩失败：'+err.message+'\n改用直接上传。'); await uploadOneFile(file); }
        } else { await uploadOneFile(file); }
    }

    // Settings switches
    randomSwitch.addEventListener('change', () => { random = randomSwitch.checked; loadFeed(); });
    autoplaySwitch.addEventListener('change', () => { autoplay = autoplaySwitch.checked; if (autoplay && !playing) { playing = true; updatePlayback(); } });

    // ---------------------------------------------------------------- init
    pagesEl.style.setProperty('--page', 1);
    loadFeed();

})();
