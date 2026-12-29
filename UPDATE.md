# Creative CLI 共享更新器

creative_update.py 是 Adobe Creative CLI、Sony IEDT 和 DJI Studio CLI 共用的更新器。三边分发同一份脚本，把 creative_update.py 和本说明放在部署后的安装根目录。脚本只使用 Python 3.10 及以上版本的标准库，支持 Windows 与 POSIX。运行更新器不需要安装第三方 Python 包。

| 项目 | 建议的 PROJECT | 自动检查环境变量 |
|---|---|---|
| Adobe Creative CLI | adobe | CREATIVE_UPDATE_ADOBE |
| Sony IEDT | iedt | CREATIVE_UPDATE_IEDT |
| DJI Studio CLI | dji | CREATIVE_UPDATE_DJI |

PROJECT 会转成小写作为状态目录名。环境变量名是 CREATIVE_UPDATE_ 加 PROJECT 的大写形式。也可以传入完整项目名，例如 dji-studio-cli 对应 CREATIVE_UPDATE_DJI-STUDIO-CLI。短名在 shell 中更方便。

每个部署根只维护自己的程序和 .creative-update 状态。状态、缓存、备份和包都不应进入源码仓库或发布压缩包。本仓库中的开发树本身受保护，不能作为升级目标。

## 命令与结果

接口固定为：

~~~text
python creative_update.py PROJECT VERSION [--check|--rollback|--auto] [--json] [--yes]
~~~

VERSION 是调用程序当前运行的语义化版本，格式为 MAJOR.MINOR.PATCH，可带预发布或构建后缀，例如 1.0.0。默认模式、--check 和 --auto 都按这个版本判断是否需要升级。已安装状态记录的版本高于调用方传入值时，更新器采用两者中较高的版本，避免旧进程把新版本降回去。

- 默认模式执行升级。它读取最新清单，选择所有正式版中语义版本最高的一项。只有高于当前版本时才安装。已安装状态没有记录的环境把调用方版本视为当前版本，所以首次安装可从 0.9.0 或 0.0.0 开始。预发布版不会被自动选中。
- --check 验证清单并报告是否有更新。它总是重新读取清单，不读取 24 小时检查缓存，不下载包，不写安装文件或状态。
- --rollback 用上一版本的校验备份恢复整个已管理文件集合。它不访问更新源，也不要求 creative_update.json 可用。回滚需要已有成功升级留下的状态。新版本新增的文件会移走，被替换或删除的旧文件会恢复。旧版本安装时由更新器创建的空目录会重建，新版安装时由更新器创建、移走新版文件后最终为空的目录会自底向上清理。预先存在且非更新器创建的目录即使为空也保留。含有未管理用户文件或用户子目录的目录不会被删除。升级前就存在且从未由更新器管理的文件保持不动。
- --auto 只用于交互式自动检查。stdout 始终为空。真正安装新版本或遇到失败时只向 stderr 写一条提醒。自动模式的退出码为 0，失败不会改变宿主命令的退出码。未启用或不在终端时会直接返回，不做网络和磁盘操作。
- --json 让普通模式在 stdout 输出一个 JSON 对象，错误以 JSON 写到 stderr。--auto 配 --json 时，唯一的提醒也是 stderr 上的一行 JSON。
- 升级和回滚在非交互环境中必须加 --yes。交互终端中没有 --yes 时会先询问，确认内容写到 stderr，因此 --json 的 stdout 仍然干净。

退出码为 0 成功，1 运行或文件系统失败，2 参数或本地配置错误，3 签名、哈希、传输或压缩包未通过信任检查，4 目标是开发目录或其他受保护根目录，5 缺少确认、没有可回滚备份或更新锁被占用，130 为用户中断。

成功升级的 JSON 包含 action、status、project、from、to、files、backup、manifestSha256 和 packageSha256。--check 包含 current、latest、available。回滚包含 from 和 to。状态文件只存于安装根的 .creative-update/PROJECT 下。

## 安装根策略

部署后的安装根由脚本自身位置确定。例如把脚本放在 C:\Apps\AdobeCLI\creative_update.py 并使用部署目录中的 Python 启动，目标就是 C:\Apps\AdobeCLI。请复制脚本到部署目录后从那里运行，不要从源码仓库中的副本操作另一个目录。

每个部署根需要一个运行时生成的 creative_update.json。它是本地信任锚，不是下载内容。下面两种信任方式选一种。

### 可信 Ed25519 签名（推荐长期使用）

~~~json
{
  "schema": 1,
  "projects": {
    "adobe": {
      "manifest": "https://updates.example/creative/adobe/manifest.json",
      "trust": {
        "mode": "signature",
        "ed25519PublicKeys": [
          "这里填写原始 32 字节 Ed25519 公钥的标准 Base64"
        ]
      }
    }
  }
}
~~~

公钥列表可放 1 到 16 把，任一可信密钥的有效签名即可通过。轮换密钥时先发布带新旧两把公钥的客户端策略，再用新私钥签名。私钥只留在发布环境，不能写进配置、压缩包或仓库。

也可以是单项策略文件：顶层直接写 schema、可选的 project、manifest 和 trust。清单可使用本地绝对路径、相对配置文件目录的路径、file URL 或 HTTPS URL。远程清单必须使用系统默认信任库验证 TLS 证书，不允许降级到 HTTP，也不接受带用户名密码的 URL。HTTPS 重定向同样只能指向 HTTPS。

### 外部固定清单哈希

~~~json
{
  "schema": 1,
  "projects": {
    "adobe": {
      "manifest": "https://updates.example/creative/adobe/manifest.json",
      "trust": {
        "mode": "manifest-sha256",
        "sha256": "这里填写外部信任渠道固定的 64 位清单 SHA-256"
      }
    }
  }
}
~~~

这个模式对清单原始字节算 SHA-256，空白和键顺序也参与计算，再与安装根策略中的固定值比较。固定值必须随客户端安装包、管理员配置或 MDM 等独立于更新源的渠道交付。每次更换清单都要同时部署新的固定值。只在首次安装时放一个常量并不能持续验证后续清单。

无论选哪种方式，更新器都不会从清单内部取公钥或期望哈希。安装根策略应由管理员或安装器保护。能随意修改安装根和宿主程序的同一系统账户拥有相同的本机权限，本地策略不是对抗这种账户的沙箱边界。

### 环境变量的含义

CREATIVE_UPDATE_PROJECT 同时用于自动检查门控和选择更新源。解析时先去掉首尾空白，再按不区分大小写的 ASCII 值分类。默认升级、--check 和 --auto 使用同一套分类，不会各自解释环境变量。

- 设为 0、false、no 或 off 表示关闭自动检查。对普通调用，关闭值与未设置或全空白一样，只表示不使用环境变量覆盖，仍会读取安装根的 creative_update.json 完成升级或检查。--rollback 只操作本地备份状态，不读取更新源。
- 设为 1、true、yes、on、enable 或 enabled 表示启用自动检查并使用安装根策略。对普通调用，这些值同样明确选择安装根 creative_update.json。
- 其他任何非空字符串都是显式更新源覆盖，不是另一个布尔开关。它同样启用自动检查，并绕过安装根策略中的 manifest 位置。值可以是本地策略 JSON 文件、内联策略 JSON、本地清单路径、file URL 或 HTTPS 清单 URL。指向 HTTPS 清单或普通本地清单时沿用安装根 creative_update.json 中的 trust。本地完整策略文件或内联完整策略自带 trust。相对环境变量路径按安装根解析。

例如 enabled 会选择安装根策略，enabledd、disabled 或 release-channel 都属于第三种情况，会被当作显式源位置处理。只有上列关闭值会关闭自动检查，也只有上列开启值表示使用根配置的纯开关。

自动检查只在值为开启值或显式源覆盖，且提醒所在的 stderr 是终端时运行。更新器自身的 stdout 可以重定向。Adobe CLI 的接入层已经先核对用户终端上的 stdin 与 stderr，再隐藏启动子进程，所以子进程里的 stdin/stdout 即使被重定向，stderr 仍连接真实控制台。其他接入层也应只在用户交互命令上调用 --auto。脚本在管道、CI、服务、重定向 stderr 或非交互子进程中会直接关闭自动模式。

## 清单与包格式

签名清单是一个信封。payload 是要签名的清单，signatures 中 algorithm 固定为 Ed25519，signature 是 64 字节签名的标准带填充 Base64。

~~~json
{
  "schema": 1,
  "payload": {
    "schema": 1,
    "project": "adobe",
    "releases": {
      "1.1.0": {
        "package": {
          "url": "adobe-1.1.0.zip",
          "sha256": "包的 64 位十六进制 SHA-256",
          "size": 12345678
        }
      }
    }
  },
  "signatures": [
    {
      "algorithm": "Ed25519",
      "keyId": "release-2026",
      "signature": "这里填写签名 Base64"
    }
  ]
}
~~~

固定哈希模式直接使用上面的 payload 作为清单文件，不需要信封。payload.schema 和信封 schema 都是 1。project 必须与调用的 PROJECT 匹配。releases 不能为空，每个键必须是正式或预发布的语义版本，每项必须有 package.url 和 64 位十六进制 package.sha256。size 可省略，存在时必须与实际下载字节数一致且不超过 512 MiB。

签名覆盖 payload 的规范 JSON 字节：键按 Unicode 码位排序，去掉多余空白，分隔符为逗号和冒号，UTF-8 编码，禁止 NaN 和负数以外的非有限数值。发布辅助函数 canonical_json_bytes 和 sign_manifest 直接生成并签署这些字节。解析器拒绝重复 JSON 键，避免同一份 JSON 在不同实现中得到不同含义。校验签名时重新序列化解析后的 payload，因此信封缩进和键顺序不影响签名，payload 的任何语义改动都会使签名失效。校验固定清单哈希时使用文件原始字节。

相对 package.url 按配置清单位置的父位置解析。HTTPS 清单引用的包必须也是 HTTPS。本地或 file 清单可引用相对本地文件、file URL 或 HTTPS 包。包先限制大小并流式落盘，同时计算 SHA-256，与签名清单中的值一致后才交给 ZIP 解析器。任何一项不符都不会创建备份或替换安装文件。

## 安全解压与事务

ZIP 中的所有路径先完整检查，再创建解压目录。路径必须使用正斜杠、相对安装根且可移植。绝对路径、盘符、反斜杠、空段、点段、.. 穿越、控制字符、末尾点或空格、Windows 保留设备名、大小写碰撞、重复项以及同一路径同时作为文件和目录都会被拒绝。符号链接、其他特殊文件、加密项和存储或 Deflate 之外的压缩方法也会被拒绝。安装状态目录、版本控制元数据和根 creative_update.json 不能由包替换。

默认上限是压缩包 512 MiB、单文件 512 MiB、解压总量 1 GiB、最多 20000 个文件、路径 240 字符、深度 32 层。单个大文件压缩比超过 200 会被视为可疑炸弹。读取使用分块流，并同时核对 ZIP 头声明、实际写出字节和 CRC。POSIX 上普通文件权限归一为 0644，带执行位的文件为 0755，不保留 setuid 或其他特殊位。

升级分三段落盘。先把本次会被覆盖的旧文件以及上一版本管理而本次删除的文件重命名到同卷备份目录，再建立新目录，最后把已校验的暂存文件重命名到最终位置。提交时原子写入 state.json，然后删除更早的一份备份。任一阶段抛错，更新器按 pending.json 把新增文件移到垃圾桶并恢复备份。进程崩溃留下的 pending.json 会在下一次升级或回滚持锁时完成恢复或确认已提交，因此不要手工删除 .creative-update/PROJECT/pending.json。

旧文件使用重命名离开最终路径，运行中的 Windows exe 可继续从备份路径执行，新 exe 在同一路径就位。回滚同样先把当前已管理文件重命名到 .creative-update/PROJECT/trash 再恢复旧文件，所以正在运行的新版 exe 也能回滚。Windows 会阻止删除仍在运行的映像，这类垃圾桶目录可能保留到进程退出后的下一次更新操作再清理，不影响已经提交的版本状态。

更新器只管理自己安装过的文件。首次升级前已经存在、随后被同名包文件覆盖的文件会保存在备份中，回滚首次安装时会恢复它们。未出现在包中且从未由更新器管理的用户文件不会被删除。已有目标路径上的符号链接、junction 或其他重解析点会被拒绝，包内容不会沿链接写出安装根。

根目录或其任一父目录含 .git、.hg、.svn，根目录含 pyproject.toml、setup.py、Cargo.toml、go.mod、项目构建文件或根层 .cs/.fs 源码时，脚本判定为开发树。文件系统根和用户主目录也受保护。--check 仍可只读运行，升级、回滚和自动模式在写入前退出 4。发布包应只含运行所需成品、creative_update.py、UPDATE.md 及运行依赖，不能把源码工作区直接压缩发布。

## 24 小时自动检查

自动模式首次成功验证清单后，把原始清单字节、策略指纹、项目、校验时间和清单摘要原子写入 .creative-update/PROJECT/cache/check.json。指纹包含项目、规范化后的清单位置和信任策略。24 小时内再次触发时，只有项目、策略和年龄都匹配才使用缓存。年龄在 0 到 86400 秒之间算新鲜，未来时间或恰好满 24 小时都重新获取。失败检查不写缓存。

命中缓存不代表直接相信缓存里的版本号。更新器每次都会用当前安装根策略重新校验缓存的原始字节，Ed25519 模式重验签名，固定哈希模式重比原始字节 SHA-256。缓存被改写、损坏、策略更换或密钥轮换后会自动重新获取。新的有效清单在 24 小时窗口内不会主动拉取，这是自动检查的节流语义。--check 和默认升级不受该缓存限制。

有更新时自动模式直接安装，不提示确认，因为开启值或显式源覆盖本身就是用户的管理员级选择。关闭值、未设置或非交互调用不会消耗缓存，也不会改变安装。没有更新时不输出任何内容。只有安装成功或发生跳过更新的提醒时才写 stderr。缓存只避免重复检查清单，真正安装时仍会下载并校验包。

## 发布流程

下面是在发布机上操作的完整流程。它只生成并签名发布物，不提交 Git，不推送分支，也不触碰三个项目的源码。

先构建每个项目自己的运行成果并放进空的暂存目录。Adobe 项目按它的 build.ps1 生成运行用 exe 与扩展文件，IEDT 按 sony-imaging-edge-cli 的构建流程生成 iedt.exe 及其运行依赖，DJI 按自己的打包流程生成启动器和运行所需模块。把共享的 creative_update.py 与 UPDATE.md 也复制到暂存目录。不要复制 .git、.creative-update、creative_update.json、私钥、测试缓存或整个开发环境。发布包不应含 pyproject.toml 等源工程标记。

~~~powershell
$repo = 'C:\src\adobe-creative-cli'  # 改为发布机上的源码目录
$py = "$HOME\.conda\envs\adobecli\python.exe"
if (!(Test-Path -LiteralPath $py)) {
    $py = "$HOME\AppData\Local\Programs\Python\Python314\python.exe"
}
$project = 'adobe'
$version = '1.1.0'
$work = Join-Path $env:TEMP ("creative-release-" + [guid]::NewGuid().ToString('N'))
$stage = Join-Path $work 'stage'
$null = New-Item -ItemType Directory -Path $stage

# 在这里运行项目构建，并把实际运行成品复制进 $stage。
# 例如 Adobe 的成品由 build.ps1 产生，IEDT 与 DJI 使用各自仓库的构建步骤。
Copy-Item -LiteralPath "$repo\creative_update.py" -Destination $stage
Copy-Item -LiteralPath "$repo\UPDATE.md" -Destination $stage

$packageName = "$project-$version.zip"
$packagePath = Join-Path $work $packageName
$env:CU_STAGE = $stage
$env:CU_PACKAGE = $packagePath
@'
import os, stat, zipfile
from pathlib import Path
stage = Path(os.environ["CU_STAGE"]).resolve()
out = Path(os.environ["CU_PACKAGE"]).resolve()
with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
    for path in sorted(stage.rglob("*")):
        rel = path.relative_to(stage)
        arc = rel.as_posix()
        lower = arc.lower()
        if lower == "creative_update.json" or rel.parts[0].lower() in {".creative-update", ".git", ".hg", ".svn"}:
            raise SystemExit("unexpected private path in stage: " + arc)
        if path.is_symlink():
            raise SystemExit("symlink in stage: " + arc)
        if path.is_dir():
            info = zipfile.ZipInfo(arc + "/")
            info.external_attr = (stat.S_IFDIR | 0o755) << 16
            archive.writestr(info, b"")
        elif path.is_file():
            mode = 0o755 if path.stat().st_mode & 0o111 else 0o644
            info = zipfile.ZipInfo.from_file(path, arc)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = (stat.S_IFREG | mode) << 16
            archive.writestr(info, path.read_bytes())
        else:
            raise SystemExit("special file in stage: " + arc)
'@ | & $py -B -
Remove-Item Env:CU_STAGE, Env:CU_PACKAGE
~~~

第一次发布先生成签名密钥。私钥保存在发布机受保护的离线位置，只把公钥写进客户端策略。下面的私钥是 32 字节原始种子的 Base64，应与密码保管系统或受 ACL 保护的文件一起管理。

~~~powershell
$keyDir = 'D:\secure\creative-release-keys'
$null = New-Item -ItemType Directory -Force -Path $keyDir
Push-Location $repo
try {
    $pair = (& $py -B -c "import json, creative_update as u; print(json.dumps(u.generate_signing_key()))") | ConvertFrom-Json
} finally { Pop-Location }
[IO.File]::WriteAllText("$keyDir\adobe.ed25519.key", $pair.private_key, [Text.UTF8Encoding]::new($false))
Write-Output "客户端配置使用的公钥：$($pair.public_key)"
~~~

把包和已签名清单发布到源目录。包应先上传并保持不可变，manifest.json 最后原子替换，这样客户端不会看到指向尚未上传包的清单。下面用本地源目录演示，生产时把同一目录放到证书有效的 HTTPS 静态文件服务即可。相对 package.url 会相对清单位置解析。

~~~powershell
$feed = "D:\creative-feed\$project"
$null = New-Item -ItemType Directory -Force -Path $feed
Move-Item -LiteralPath $packagePath -Destination (Join-Path $feed $packageName) -Force
$packageFile = Join-Path $feed $packageName
$packageSha = (Get-FileHash -LiteralPath $packageFile -Algorithm SHA256).Hash.ToLowerInvariant()
$packageSize = (Get-Item -LiteralPath $packageFile).Length

$env:CU_PROJECT = $project
$env:CU_VERSION = $version
$env:CU_FEED = $feed
$env:CU_PACKAGE_NAME = $packageName
$env:CU_PACKAGE_SHA = $packageSha
$env:CU_PACKAGE_SIZE = [string]$packageSize
$env:CU_PRIVATE_KEY = (Get-Content -LiteralPath "$keyDir\adobe.ed25519.key" -Raw).Trim()
try {
    Push-Location $repo
    try {
        @'
import json, os
from pathlib import Path
import creative_update as update
feed = Path(os.environ["CU_FEED"])
payload = {
    "schema": 1,
    "project": os.environ["CU_PROJECT"],
    "releases": {
        os.environ["CU_VERSION"]: {
            "package": {
                "url": os.environ["CU_PACKAGE_NAME"],
                "sha256": os.environ["CU_PACKAGE_SHA"],
                "size": int(os.environ["CU_PACKAGE_SIZE"]),
            }
        }
    },
}
envelope = update.sign_manifest(payload, os.environ["CU_PRIVATE_KEY"], key_id="release-2026")
target = feed / "manifest.json"
temporary = feed / "manifest.tmp"
temporary.write_text(json.dumps(envelope, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
os.replace(temporary, target)
'@ | & $py -B -
    } finally { Pop-Location }
} finally {
    Remove-Item Env:CU_PRIVATE_KEY, Env:CU_PROJECT, Env:CU_VERSION, Env:CU_FEED, Env:CU_PACKAGE_NAME, Env:CU_PACKAGE_SHA, Env:CU_PACKAGE_SIZE -ErrorAction SilentlyContinue
}
~~~

需要保留多个可下载版本时，把每个版本的 package 项一并放进 payload.releases。自动升级只选最高正式版，旧版本保留在清单里方便审计或人工取用。包文件名应带版本且一经发布不再改写，否则已固定到旧 SHA-256 的客户端会拒绝下载内容。

使用外部固定哈希时不需要 Ed25519 私钥或签名信封。沿用上面构造 payload 的代码，把生成信封的两行替换为直接写 payload，再计算最终文件的原始字节哈希：

~~~python
# payload 与上例相同。固定哈希模式直接发布明文 payload。
target = feed / "manifest.json"
temporary = feed / "manifest.tmp"
text = json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
temporary.write_text(text, encoding="utf-8")
os.replace(temporary, target)
~~~

然后在 PowerShell 中计算并写进客户端信任策略：

~~~powershell
$manifestHash = (Get-FileHash -LiteralPath (Join-Path $feed 'manifest.json') -Algorithm SHA256).Hash.ToLowerInvariant()
Write-Output $manifestHash
~~~

发布机应把该固定值交给安装器、管理配置或 MDM，与客户端策略一起部署。固定哈希模式下每发一份新清单都要更新客户端策略中的 sha256。若用其他工具生成明文清单，请直接对最终文件算哈希，之后不要重写文件。

## 客户端部署与验证

安装器首次部署时把运行成品、creative_update.py 和 UPDATE.md 放进安装目录，并在同目录生成 creative_update.json。它可以只列当前项目，也可用 projects 一次列三个项目。三个项目各有自己的安装根和状态，互不共享备份。

~~~powershell
$install = 'C:\Apps\AdobeCLI'
$project = 'adobe'
$python = "$HOME\.conda\envs\adobecli\python.exe"

# 本地源验收。若策略里已写最终 HTTPS URL，可省略下面的临时环境变量。
$env:CREATIVE_UPDATE_ADOBE = "$feed\manifest.json"
& $python -B "$install\creative_update.py" $project 1.0.0 --check --json
& $python -B "$install\creative_update.py" $project 1.0.0 --yes --json
& $python -B "$install\creative_update.py" $project 1.1.0 --rollback --yes --json
Remove-Item Env:CREATIVE_UPDATE_ADOBE
~~~

验收时先确认 --check 返回 available:true 和目标最新版本，再升级并核对新文件。回滚会回到 1.0.0，并删除仅 1.1.0 引入的文件。再次回滚因没有上一份备份而退出 5。检查 .creative-update/PROJECT 中只有当前状态、当前升级备份、缓存和必要的临时垃圾桶，没有源码或私钥。

正式启用自动检查时，把 CREATIVE_UPDATE_PROJECT 设为开启值并让用户启动交互式宿主命令。签名模式的策略 URL 长期不变，所以通常设为 1 即可。实际测试时也可把它临时设为开启别名，或用其他非空值显式覆盖为本地 manifest.json 或策略文件路径。更新器不创建计划任务或后台服务，所有检查都发生在接入层调用 --auto 的那一刻。

Python 宿主可在交互入口导入并调用：

~~~python
from creative_update import maybe_auto_update

# __version__ 是当前程序版本。正常接入不要传 interactive 覆盖值。
maybe_auto_update("dji", __version__)
~~~

该函数不写 stdout，不向宿主抛更新错误，自动安装或跳过提醒只走 stderr。它仍会按上面的分类核对环境变量，并检查 stderr 终端。DJI 等 Python 程序应只从真正处理交互命令的路径调用，参数帮助、版本查询、后台服务和机器调用不需要触发。C# 宿主可在已确认 stdin 与 stderr 均为交互终端且环境变量分类为开启值或显式源覆盖后启动 python -B creative_update.py PROJECT VERSION --auto，并忽略其退出码。Adobe CLI 的 update 桥接已采用这一方式。

## 独立测试

测试只依赖标准库，所有写入都在临时目录。Windows 上的运行中 exe 用例会复制系统 sort.exe 作为可执行映像，分别验证升级和回滚都能在进程仍运行时替换路径下的文件。

~~~powershell
$python = "$HOME\.conda\envs\adobecli\python.exe"
& $python -B -m unittest -v test_creative_update
~~~

覆盖项包括 RFC 8032 Ed25519 向量、篡改和错误密钥、精确固定哈希、清单规范化与重复键、语义版本排序、HTTP 和重定向降级拒绝、HTTPS 大小限制与包 SHA-256、ZIP 路径穿越、盘符、反斜杠、保留设备名、链接、重复和大小写冲突、压缩炸弹上限、环境开关的大小写和空白归一、普通调用与自动模式的一致性、显式源覆盖的路径和 URL 与内联策略、24 小时缓存边界与缓存重验、stderr-only 自动模式、交互确认、非交互 --yes 门控、完整升级回滚、旧版与新版空目录恢复和清理、预先存在及含用户文件的目录保留、备份篡改拒绝、安装中途失败自动恢复、崩溃日志恢复、开发目录保护，以及 Windows 真实运行中 exe 的升级与回滚。
