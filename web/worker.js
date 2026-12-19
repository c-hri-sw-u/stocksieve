// 计算 worker：在浏览器里用 Pyodide 跑 Python（pandas），执行筛选代码。
// 和本地网站共用同一份 Python 源码（app/*.py），由 scripts/build_web.py 拷到 py/ 下。
importScripts("storage.js");
// Pyodide 优先从同一网站的 pyodide/ 目录加载（scripts/fetch_pyodide.py 放进去的），失败再试 CDN。
// 只靠 cdn.jsdelivr.net 的话，在连不上它的网络里计算环境会一直加载失败。
const PYODIDE_VERSION = "0.29.3";  // 和 scripts/fetch_pyodide.py 保持一致
const SOURCES = [
  new URL("pyodide/", self.location.href).href,
  `https://cdn.jsdelivr.net/pyodide/v${PYODIDE_VERSION}/full/`,
];

let py = null, X = null;
const say = (stage) => postMessage({ type: "progress", stage });
const PACKAGES = ["numpy", "pandas", "pyarrow"];

// py.loadPackage 某个包下载或加载失败时不会报错，只在控制台打一行「Failed to load pyarrow」就继续，
// 之后读数据才报 ModuleNotFoundError: No module named 'pyarrow'。所以装完要逐个检查，缺了就再试一次，
// 还缺就报错（换下一个地址，或者把真正的原因告诉页面）。
// 下载筛选程序的源码：不检查状态的话，503 之类的错误页会被当成 Python 代码写进去，报出看不懂的语法错误
async function getText(url) {
  let err = null;
  for (let i = 0; i < 3; i++) {
    try {
      const r = await fetch(url, { cache: "no-cache" });
      if (r.ok) return await r.text();
      err = new Error(`下载 ${url} 失败：HTTP ${r.status}`);
    } catch (e) { err = new Error(`下载 ${url} 失败：${e.message || e}`); }
    await new Promise((res) => setTimeout(res, 1000 * (i + 1)));
  }
  throw err;
}

async function loadPackages() {
  let missing = PACKAGES, errors = [];
  for (let i = 0; i < 2 && missing.length; i++) {
    if (i) say(`重新加载 ${missing.join("、")}`);
    errors = [];
    await py.loadPackage(missing, { errorCallback: (m) => errors.push(String(m)) });
    missing = PACKAGES.filter((p) => !py.loadedPackages[p]);
  }
  if (missing.length) {
    const why = errors.filter((m) => !/^The following error/.test(m)).join(" ").slice(0, 200);
    throw new Error(`${missing.join("、")} 加载失败${why ? "（" + why + "）" : ""}`);
  }
}

async function boot() {
  const t0 = performance.now();
  say("加载 Python 运行环境");
  const errs = [];  // 每个地址失败的原因；都失败时报第一个（本站的）原因，CDN 连不上往往只是附带的
  for (const url of SOURCES) {
    try {
      importScripts(url + "pyodide.js");
      py = await loadPyodide({ indexURL: url });
      say("加载 pandas");
      await loadPackages();
      break;
    } catch (e) {
      errs.push(String(e && e.message || e)); py = null;
      say("换一个地址加载 Python 运行环境");
    }
  }
  if (!py) throw new Error("无法加载 Python 运行环境（多半是网络不稳，请重试）：" + errs[0].slice(0, 200));
  say("加载筛选程序");
  const files = JSON.parse(await getText("py/files.json"));
  for (const f of files) {
    const path = "/home/pyodide/" + f;
    py.FS.mkdirTree(path.slice(0, path.lastIndexOf("/")));
    py.FS.writeFile(path, await getText("py/" + f));
  }
  py.runPython("import sys; sys.path.insert(0, '/home/pyodide')");
  X = py.pyimport("xg_web");
  postMessage({ type: "ready", ms: Math.round(performance.now() - t0) });
}

const ready = boot().catch((e) => {
  // 告诉页面：计算环境起不来了，别让调用一直等
  postMessage({ type: "fatal", error: String(e && e.message || e) });
  throw e;
});

const handlers = {
  // 把本机缓存的数据文件交给 Python，读进内存
  async loadData(manifest) {
    const dir = "/xgdata";
    py.FS.mkdirTree(dir);
    for (const n of py.FS.readdir(dir)) if (n !== "." && n !== "..") py.FS.unlink(dir + "/" + n);
    const missing = [];  // 索引里记着已下载、本机缓存里却没有的文件（浏览器清掉了网站数据）
    for (const f of manifest.files) {
      if (f.kind === "history") continue;  // 更早的历史用到时才载入（addHistory）
      const buf = await XGStore.get(f.name);
      if (buf) py.FS.writeFile(dir + "/" + f.name, new Uint8Array(buf));
      else missing.push(f.name);
    }
    const r = { ...JSON.parse(X.load_files(JSON.stringify(manifest), dir)), missing };
    for (const n of py.FS.readdir(dir)) if (n !== "." && n !== "..") py.FS.unlink(dir + "/" + n);  // 已经在内存里了，删掉省空间
    return r;
  },
  // 把更早的历史（几个年份文件）接到已载入的数据前面
  async addHistory(names) {
    const dir = "/xghist";
    py.FS.mkdirTree(dir);
    try {
      const missing = [];
      for (const n of names) {
        const buf = await XGStore.get(n);
        if (buf) py.FS.writeFile(dir + "/" + n, new Uint8Array(buf));
        else missing.push(n);
      }
      if (missing.length) return { ok: false, missing, error: "本机缓存里的部分历史数据不见了" };
      return JSON.parse(X.add_history(JSON.stringify(names), dir));
    } finally {
      for (const n of py.FS.readdir(dir)) if (n !== "." && n !== "..") py.FS.unlink(dir + "/" + n);
    }
  },
  run(market, start, end, code) { return JSON.parse(X.run(market, start, end, code)); },
  // 调 xg_web 里的其他函数（提示词、解析模型输出等）
  call(fn, ...args) {
    const v = X[fn](...args);
    return typeof v === "string" && (fn === "parse_answer" || fn === "call_params" || fn === "fix_model" || fn === "examples") ? JSON.parse(v) : v;
  },
  get(name) { return X[name]; },
};

onmessage = async (e) => {
  const { id, cmd, args } = e.data;
  try {
    await ready;
    postMessage({ id, ok: true, result: await handlers[cmd](...(args || [])) });
  } catch (err) {
    const msg = String(err && err.message || err);
    // Python 运行环境崩了（多半是内存不够）：之后的调用都会失败，让页面重启 worker
    if (py && /fatal/i.test(msg)) {
      postMessage({ id, ok: false, error: "计算环境内存不够崩溃了，已重新启动。请缩短时间范围再试" });
      postMessage({ type: "crashed" });
      return;
    }
    postMessage({ id, ok: false, error: msg });
  }
};
