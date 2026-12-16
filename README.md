# config_manager

[![CI](https://github.com/ycpss91255-lab/config_manager/actions/workflows/ci.yaml/badge.svg)](https://github.com/ycpss91255-lab/config_manager/actions/workflows/ci.yaml)
![Coverage](doc/badge/coverage.svg)
[![License](doc/badge/license.svg)](./LICENSE)

集中式 config 管理系統。以 Git 為版控核心：納管、驗證後修改、進版、退版、偏離偵測。
正規的設定變更經由服務提供的操作完成。Web UI 與 CLI 目前支援的操作如下；備份與還原另使用專用指令。

目標版本 **v0.10.0**（功能完整、可正式投入使用）。設計見 `config-manager-design.pdf`。

---

## Web UI 與 CLI 能做什麼

| 操作 | Web UI | CLI |
|---|---|---|
| 列出納管項目與狀態（含偏離） | 可以 | `just cfg list` |
| 納管（選檔、偵測格式與歧義） | 可以 | `just cfg browse`、`just cfg inspect`、`just cfg import` |
| 修改參數值、存草稿、捨棄變更（清掉草稿）、進版 | 可以 | 還沒有 |
| 查看歷史、退版 | 可以 | 還沒有 |
| 偏離處置（「以來源覆蓋目標」「將目標現況納入來源」「先納入、待修正」「以來源重新寫出」）、寫出修復 | 可以 | 還沒有 |
| 搜尋參數名稱與值 | 可以 | 還沒有 |
| 解除納管 | 可以 | 還沒有 |
| 開發者：維護白名單、產生 schema、指定型別、編輯屬性 | 可以 | 還沒有 |
| 新納管預設主機名稱：查看（兩種角色）；確認或修改（開發者） | 可以（「設定」） | 還沒有 |
| 備份、還原 | 沒有 | `just docker backup`、`just docker restore`（見 [`doc/DEPLOYMENT.md`](doc/DEPLOYMENT.md)） |

CLI 現有的指令如下。**`just cfg` 是在這台機器上直接執行 CLI，不是在容器裡**：照下面的步驟用 Docker 把服務起起來，只代表服務在容器裡起來了，不代表這台機器上的 `just cfg` 已經能用。它需要這台機器另外有 CLI 的執行環境，目前沒有提供完整的安裝步驟；從零 clone 之後能不能直接用，也沒有驗證過。

```bash
just cfg list
just cfg browse --path <白名單內的目錄>
just cfg inspect --source <檔案> --format <yaml|json|toml|ini|raw>
just cfg import --source <檔案> --format <格式> --name <姓名> --email <email>
```

- 都連到這台機器上執行中的服務（預設 `http://127.0.0.1:8080`，可用 `--api` 改）。
- `just cfg import` 與網頁走同一套規則：要先取得編輯權，別人正在編輯時會被拒絕；角色預設是一般使用者，開發者加 `--role developer`。
- `just cfg serve` 是直接在這台機器上起後端；一般請用下面「安裝與快速開始」裡各平台第 3 步的啟動指令（Linux 是 `just docker up`，macOS、Windows 是 `just docker bridge up`）。

## 支援平台

這裡只寫**有什麼證據**；沒有證據的一律標「未驗證」，不寫成「已支援」。三種證據分開看：

- **CI 自動化**：GitHub Actions 的 `ubuntu-latest` 上每次自動跑的檢查。它證明那些檢查在 CI 上通過，**不等於有人照這份 README 操作過**。
- **照 README 的自動化操作**：由程式照下面「安裝與快速開始」的步驟，從乾淨的目錄跑過，固定在某一個 commit。**不是真人操作**；之後步驟改了要重跑。紀錄在 [#348](https://github.com/ycpss91255-lab/config_manager/issues/348)。
- **真人照文件操作**：有人照這份 README 從零走過一次，並留下紀錄。

| 平台 | 網路模式 | CI 自動化 | 照 README 的自動化操作 | 真人照文件操作 |
|---|---|---|---|---|
| Linux（Ubuntu） | `host`（預設） | 有：建映像；`host` 與 `bridge` 各實際起一次服務、確認只有本機連得到；開發模式從零起一次；備份與復原演練。都用隔離的專案名與暫存目錄，**不是照 README 的步驟** | 有：GitHub 的 Ubuntu runner 上照第 1～5 步跑現場部署與開發模式，每一步都成功；頁面用指令取得，沒有開瀏覽器；第 6 步只讀了設定頁用的資料（2026-11-25，`103fa2a`） | 未驗證 |
| macOS（Docker Desktop） | `bridge` | 沒有 | 有：一台 Mac mini（macOS 27.2.1、Apple Silicon、Docker Desktop 4.102.0、內建 bash 3.2.57、Homebrew 的 just 1.59.0）上照下面 macOS 段第 1～6 步跑一次，每一步都成功：`just docker bridge up` 約 4 分鐘建置並啟動，含映像自帶的規格；瀏覽器經 SSH 通道開 `http://localhost:8081`，以一般使用者納管一份 YAML、改值進版、主機上改檔造成偏離後以來源覆蓋、退版，主機上的檔每一步內容正確，擁有者與權限沒變；`just docker bridge stop` 後不帶 `CM_TARGET_ROOT` 再 `just docker bridge up`，照 `.env` 用同一個資料夾、`.env` 位元組不變、已進版的內容與歷史都在（2026-12-16，`5b13780`）。由 AI 經 ssh 與內建瀏覽器操作，不是真人；Homebrew 與 `brew install git just` 由維護者在那台 Mac 上操作。舊版步驟（不用 `just`）另跑過兩次，第一次在建置時映像自帶的一條規格等不到服務回應而失敗（2026-11-25，`103fa2a`） | 未驗證 |
| Windows（Docker Desktop） | `bridge` | 沒有 | 沒有 | 未驗證 |

- Docker Desktop（macOS、Windows）上，預設的 `host` 網路不是主機的網路，要改用 bridge 網路的疊加檔。做法與限制見 [`doc/DEPLOYMENT.md` 的「bridge 網路」](doc/DEPLOYMENT.md#bridge-網路)。
- Windows 的 WSL2 裡直接安裝 Docker Engine 的情況，沒有評估過。
- 擴展到其他平台的評估，見 [`doc/CROSS-PLATFORM.md`](doc/CROSS-PLATFORM.md)。

## 安裝與快速開始

**下面的步驟還沒有真人照著從零走過**；用程式照著跑過的平台與結果，見上面「支援平台」。

依你的電腦，只看下面其中一段，從頭做到底：

- [Linux](#linux)
- [macOS](#macos)
- [Windows](#windows)

裝好之後怎麼操作，三個平台相同，見後面的「[怎麼使用](#怎麼使用)」。

### Linux

驗證狀況：見上面「支援平台」。

**1. 安裝前置工具**：`git`、Docker Engine（要有 `docker compose`）、`just` 1.31 以上（`justfile` 用了 `mod`，1.31 起才不必加 `--unstable`）。
- Docker：照 Docker 官方文件安裝 Docker Engine 與 Compose 外掛。
- just：發行版套件庫的版本可能太舊，例如 Ubuntu 24.04 的是 1.21.0。用官方的安裝腳本裝到自己的目錄：

  ```bash
  mkdir -p ~/.local/bin
  curl --proto '=https' --tlsv1.2 -sSf https://just.systems/install.sh | bash -s -- --to ~/.local/bin
  echo 'export PATH="$HOME/.local/bin:$PATH"' >> ~/.bashrc
  source ~/.bashrc
  ```

確認：

```bash
docker version --format '{{.Server.Version}}'
docker compose version
git --version
just --version
```

預期四行依序是：Docker 的版本號、`Docker Compose version v…`、`git version …`、`just 1.…`（1.31 以上）。

**2. 取得原始碼**：

```bash
cd ~
git clone https://github.com/ycpss91255-lab/config_manager.git
cd config_manager
```

預期：沒有 `fatal:`。之後的指令都在 `~/config_manager` 裡執行。

**3. 設定、建置並啟動**：

```bash
just docker up
```

它會依序做，每一步都會印出來：
- 用 Linux 上 Docker Engine 預設的 `host` 網路。
- 決定要管理的資料夾：
  - 第一次而且沒有指定時，用 `/opt/robot/config`。
  - 資料夾不存在時，它不會自己用 `sudo` 建，會停下並印出要你執行的指令：建資料夾，並把擁有者設成服務使用者（uid 1000）或給它寫入權限，例如 `sudo mkdir -p /opt/robot/config && sudo chown 1000:1000 /opt/robot/config`。照著做完，再執行一次 `just docker up`。
  - 要用別的資料夾：第一次執行時寫成 `CM_TARGET_ROOT=/你的/資料夾 just docker up`。
  - 選擇會寫進 `~/config_manager/.env`；`.env` 裡已經有這個設定就照它；沒有就在檔尾補上這一行，其他內容不動。每次都會印出用了哪個值。
- 建置映像：第一次要下載套件，幾分鐘。
- 啟動服務，並讀這台機器的名稱給「設定」頁預填。

預期最後：
- 列出 `config_manager_backend`、`config_manager_frontend` 兩個服務，都是 `Up`。
- 接著一行說「開 http://localhost:8081」。

**4. 開瀏覽器**：在這台機器的瀏覽器開 `http://localhost:8081`。預期看到身分輸入畫面。

**5. 第一次使用時**（只做一次）：以「🔧 開發者」進入 → 標題列「設定」→「新納管預設主機名稱」已預填這台機器的名稱，確認後按「保存」→「退出」。之後一般操作用「一般使用者」進入。還沒保存時不能納管。

要管理的設定檔放在第 3 步印出的資料夾裡。

**6. 停止與重新啟動**（在 `~/config_manager` 裡）：
- 停止：`just docker stop`。
- 再起來：`just docker up`。已經建過的部分會沿用，比較快。
- 已進版的內容、歷史、清單都留著；**還沒進版的草稿會不見**，停之前先進版。

**7. 起不來的時候**（在 `~/config_manager` 裡）：
1. 先照 `just docker up` 印出的「下一步」做。
2. 看狀態：`docker compose ps`。狀態是 `Restarting` 就是起不來、正在重試。
3. 看原因：`docker compose logs --tail 50 backend`，看 `entrypoint:` 開頭那幾行。
4. 說 8080 或 8081 已被佔用：先停掉佔用的程式，再 `just docker up`。
5. 其他情況見 [`doc/DEPLOYMENT.md`](doc/DEPLOYMENT.md) 的「起不來的時候」。

### macOS

驗證狀況：第 1～6 步由程式照著跑過一次（見上面「支援平台」）；還沒有真人照著走過。

每一個指令都在「終端機」（應用程式 → 工具程式 → 終端機）裡貼上執行。

**1. 安裝前置工具**：
1. **Docker Desktop**：
   - 到 <https://www.docker.com/products/docker-desktop/> 下載 Mac 版。晶片要選對：終端機執行 `uname -m`，印出 `arm64` 選 Apple Silicon，`x86_64` 選 Intel。
   - 打開下載的 `.dmg`，把 Docker 拖進「應用程式」。
   - 從「應用程式」打開 Docker，照畫面完成第一次設定（同意條款、可以略過登入），等選單列的鯨魚圖示不再動。
2. **Homebrew**（需要這台 Mac 的管理員密碼）：

   ```bash
   /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
   ```

   - 照畫面輸入密碼、按 Enter。
   - 裝完時畫面最後會列出「Next steps」，照它印出的指令執行，讓 `brew` 加進 `PATH`。
   - 沒照做的話，下一步打 `brew` 會出現 `zsh: command not found: brew`。這時補做：
     - Apple Silicon（Homebrew 裝在 `/opt/homebrew`）：

       ```bash
       echo 'eval "$(/opt/homebrew/bin/brew shellenv)"' >> ~/.zprofile
       eval "$(/opt/homebrew/bin/brew shellenv)"
       ```

     - Intel（Homebrew 裝在 `/usr/local`）：同樣兩行，把 `/opt/homebrew/bin/brew` 換成 `/usr/local/bin/brew`（未在 Intel Mac 上實測）。
     - 以安裝畫面印的為準。做完再打一次 `brew --version`，有印出版本號就好。
3. **git 與 just**：

   ```bash
   brew install git just
   ```

   不用另外裝 bash：`just docker bridge up` 用到的腳本在 macOS 內建的 bash 3.2 也跑得動（#562）。

確認：

```bash
docker version --format '{{.Server.Version}}'
docker compose version
git --version
just --version
```

預期：
- 四行依序是：Docker 的版本號、`Docker Compose version v…`、`git version …`、`just 1.…`（1.31 以上）。
- 出現 `Cannot connect to the Docker daemon`：Docker Desktop 還沒起好，等一下再試。

**2. 取得原始碼**：

```bash
cd ~
git clone https://github.com/ycpss91255-lab/config_manager.git
cd config_manager
```

預期：沒有 `fatal:`。之後的指令都在 `~/config_manager` 裡執行。

**3. 設定、建置並啟動**：

```bash
CM_TARGET_ROOT="$HOME/cm-targets" just docker bridge up
```

它會依序做，每一步都會印出來：
- 用 bridge 網路：Docker Desktop 上預設的 `host` 網路不是這台 Mac 的網路，所以 Mac 上一律用 `just docker bridge …` 這一組命令。
- 決定要管理的資料夾：
  - 第一次執行時用 `CM_TARGET_ROOT="$HOME/cm-targets"` 指定 `~/cm-targets`（就是上面那一行）；不存在會幫你建。
  - 要用別的資料夾：第一次執行時寫成 `CM_TARGET_ROOT=/Users/<你的帳號>/你的資料夾 just docker bridge up`。要放在家目錄底下：Docker Desktop 預設只分享 `/Users` 等幾個位置。
  - 選擇會寫進 `~/config_manager/.env`；`.env` 裡已經有這個設定就照它；沒有就在檔尾補上這一行，其他內容不動。每次都會印出用了哪個值。
- 建置映像：第一次要下載套件，幾分鐘。
- 啟動服務，並讀這台 Mac 的名稱給「設定」頁預填。

預期最後：
- 列出 `config_manager_backend`、`config_manager_frontend` 兩個服務，都是 `Up`，埠號是 `127.0.0.1:8080->8080/tcp`、`127.0.0.1:8081->8081/tcp`。
- 接著一行說「開 http://localhost:8081」。

**4. 開瀏覽器**：在這台 Mac 的瀏覽器（Chrome 或 Safari）開 `http://localhost:8081`。預期看到身分輸入畫面。自動化的瀏覽器測試只跑 Chromium，Safari **未驗證**。

**5. 第一次使用時**（只做一次）：以「🔧 開發者」進入 → 標題列「設定」→「新納管預設主機名稱」已預填這台 Mac 的名稱，確認後按「保存」→「退出」。之後一般操作用「一般使用者」進入。還沒保存時不能納管。

要管理的設定檔放在 `~/cm-targets`（或你在第 3 步指定的資料夾）裡。在 Finder 按 Shift＋Command＋H 打開家目錄就看得到。

**6. 停止與重新啟動**（在 `~/config_manager` 裡）：
- 停止：`just docker bridge stop`。
- 再起來：先確認 Docker Desktop 開著，再 `just docker bridge up`（第二次起不用再寫 `CM_TARGET_ROOT`，它已經記在 `.env`）。已經建過的部分會沿用，比較快。
- 已進版的內容、歷史、清單都留著；**還沒進版的草稿會不見**，停之前先進版。

**7. 起不來的時候**（在 `~/config_manager` 裡）：
1. 先照 `just docker bridge up` 印出的「下一步」做。
2. `Cannot connect to the Docker daemon`：打開 Docker Desktop，等鯨魚圖示不再動，再重跑第 3 步**那一整行**（含 `CM_TARGET_ROOT=…`）。第一次在這裡停下時，資料夾的設定還沒記進 `.env`，只打 `just docker bridge up` 會用到錯的資料夾。
3. 看狀態：`docker compose ps`。狀態是 `Restarting` 就是起不來、正在重試。
4. 看原因：`docker compose logs --tail 50 backend`，看 `entrypoint:` 開頭那幾行。
5. 說 8080 或 8081 已被佔用：先停掉佔用的程式，再 `just docker bridge up`。
6. 其他情況見 [`doc/DEPLOYMENT.md`](doc/DEPLOYMENT.md) 的「起不來的時候」。

### Windows

驗證狀況：**未驗證**，這一段的步驟還沒有在任何機器上照著跑過。

**直接在 Windows 的 PowerShell 裡跑：未支援。** 原因：
- 服務要求要管理的資料夾（白名單）是以 `/` 開頭的絕對路徑，`C:\…` 這種路徑會讓服務拒絕啟動。
- `just` 的命令是 bash 腳本。

所以在 **WSL 的 Ubuntu**（Windows 內建的 Linux 環境）裡做。第 1 步的前兩項在 PowerShell，其他都在 Ubuntu 的視窗裡。

換行字元不用擔心：repo 的 `.gitattributes` 寫了 `* text=auto eol=lf`，取出來的文字檔一律是 LF（`*.bat`、`*.cmd` 除外）。

**1. 安裝前置工具**：
1. **WSL 與 Ubuntu**：用「以系統管理員身分執行」打開 PowerShell：

   ```powershell
   wsl --install -d Ubuntu
   ```

   預期：
   - 下載並安裝 Ubuntu，要你設定 Ubuntu 的使用者名稱與密碼。這組帳密只在 Ubuntu 裡用，記下來。
   - 提示重新開機就重開。
2. **Docker Desktop**：到 <https://www.docker.com/products/docker-desktop/> 下載 Windows 版安裝（或在 PowerShell 執行 `winget install -e --id Docker.DockerDesktop`）。
   - 安裝時保留「Use WSL 2」的勾選。
   - 打開 Docker Desktop，照畫面完成第一次設定。
   - 到 Settings → Resources → WSL Integration，打開 **Ubuntu** → Apply & restart。
3. **在 Ubuntu 裡裝 git 與 just**：開始選單打開「Ubuntu」，之後的指令都在這個視窗裡貼上（右鍵或 Ctrl＋Shift＋V）：

   ```bash
   sudo apt update && sudo apt install -y git curl
   mkdir -p ~/.local/bin
   curl --proto '=https' --tlsv1.2 -sSf https://just.systems/install.sh | bash -s -- --to ~/.local/bin
   echo 'export PATH="$HOME/.local/bin:$PATH"' >> ~/.bashrc
   source ~/.bashrc
   ```

   不用 `apt install just`：Ubuntu 24.04 套件庫的 `just` 是 1.21.0，太舊（要 1.31 以上）。

確認（Ubuntu）：

```bash
docker version --format '{{.Server.Version}}'
docker compose version
git --version
just --version
```

預期：
- 四行依序是：Docker 的版本號、`Docker Compose version v…`、`git version …`、`just 1.…`（1.31 以上）。
- `docker: command not found`：回第 1 步的 2，確認 WSL Integration 打開了 Ubuntu，再重開 Ubuntu 視窗。
- `Cannot connect to the Docker daemon`：Docker Desktop 還沒起好，等一下再試。

**2. 取得原始碼**（Ubuntu；放在 Ubuntu 的家目錄，不要放在 `/mnt/c/…`）：

```bash
cd ~
git clone https://github.com/ycpss91255-lab/config_manager.git
cd config_manager
```

預期：沒有 `fatal:`。之後的指令都在 `~/config_manager` 裡執行。

**3. 設定、建置並啟動**（Ubuntu）：

```bash
CM_TARGET_ROOT="$HOME/cm-targets" just docker bridge up
```

它會依序做，每一步都會印出來：
- 用 bridge 網路：Docker Desktop 上預設的 `host` 網路不是這台電腦的網路，所以一律用 `just docker bridge …` 這一組命令。
- 決定要管理的資料夾：
  - 第一次執行時用 `CM_TARGET_ROOT="$HOME/cm-targets"` 指定 Ubuntu 家目錄的 `~/cm-targets`（就是上面那一行）；不存在會幫你建。
  - 要用別的資料夾：第一次執行時寫成 `CM_TARGET_ROOT=/home/<你的 Ubuntu 帳號>/你的資料夾 just docker bridge up`。用 Windows 的資料夾（`/mnt/c/…`）**未驗證**。
  - 選擇會寫進 `~/config_manager/.env`；`.env` 裡已經有這個設定就照它；沒有就在檔尾補上這一行，其他內容不動。每次都會印出用了哪個值。
- 建置映像：第一次要下載套件，幾分鐘。
- 啟動服務，並讀這台電腦的名稱給「設定」頁預填。

預期最後：
- 列出 `config_manager_backend`、`config_manager_frontend` 兩個服務，都是 `Up`，埠號是 `127.0.0.1:8080->8080/tcp`、`127.0.0.1:8081->8081/tcp`。
- 接著一行說「開 http://localhost:8081」。

**4. 開瀏覽器**：在 **Windows** 的瀏覽器（Edge 或 Chrome）開 `http://localhost:8081`。預期看到身分輸入畫面。

**5. 第一次使用時**（只做一次）：以「🔧 開發者」進入 → 標題列「設定」→「新納管預設主機名稱」已預填名稱，確認是這台電腦的名稱後按「保存」→「退出」。之後一般操作用「一般使用者」進入。還沒保存時不能納管。

要管理的設定檔放在 `~/cm-targets` 裡。從 Windows 放檔案進去：在檔案總管的網址列輸入 `\\wsl$\Ubuntu\home\<你的 Ubuntu 帳號>\cm-targets`。

**6. 停止與重新啟動**（Ubuntu，在 `~/config_manager` 裡）：
- 停止：`just docker bridge stop`。
- 再起來：先確認 Docker Desktop 開著，再 `just docker bridge up`（第二次起不用再寫 `CM_TARGET_ROOT`，它已經記在 `.env`）。已經建過的部分會沿用，比較快。
- 已進版的內容、歷史、清單都留著；**還沒進版的草稿會不見**，停之前先進版。

**7. 起不來的時候**（Ubuntu，在 `~/config_manager` 裡）：
1. 先照 `just docker bridge up` 印出的「下一步」做。
2. `Cannot connect to the Docker daemon` 或 `docker: command not found`：打開 Docker Desktop，確認 WSL Integration 打開了 Ubuntu，再重開 Ubuntu 視窗，然後重跑第 3 步**那一整行**（含 `CM_TARGET_ROOT=…`）。第一次在這裡停下時，資料夾的設定還沒記進 `.env`。
3. 看狀態：`docker compose ps`。狀態是 `Restarting` 就是起不來、正在重試。
4. 看原因：`docker compose logs --tail 50 backend`，看 `entrypoint:` 開頭那幾行。
5. 說 8080 或 8081 已被佔用：先停掉佔用的程式，再 `just docker bridge up`。
6. 其他情況見 [`doc/DEPLOYMENT.md`](doc/DEPLOYMENT.md) 的「起不來的時候」。

### 三個平台都適用

- `just` 不帶參數會列出全部命令；`just docker build`、`just docker run`、`just docker bridge run` 這些分開的命令照舊可用，見 [`doc/DEPLOYMENT.md`](doc/DEPLOYMENT.md)。
- 舊版用過的 `CM_HOSTNAME` 環境變數已經不用了，留著的話服務不會啟動，升級順序見 [`doc/DEPLOYMENT.md`](doc/DEPLOYMENT.md)。

## 怎麼使用

頁面上方工具列有「說明」（在「退出」的左邊；還沒輸入身分時，在身分表單的下方）。它照「我現在要做什麼」分段寫得比這裡完整，遇到問題先看它。這裡只寫最常用的五件事的重點。

**進入**：開 `http://localhost:8081`，填姓名與 Email，選「一般使用者」，按「進入」。
- 這不是登入，沒有密碼；姓名與 Email 會記在每一筆變更上。
- 部署模式下 10 分鐘沒有操作會自動退出，還沒進版的草稿會不見。剩 1 分鐘時畫面會提示，按「繼續使用」可以延長。

### 1. 納管：把機器上的設定檔交給系統管理
1. 按標題列的「納管」。
2. 從列出的目錄點進去找到檔案，或在上方路徑欄貼上完整路徑、按「前往」。
3. 選好檔案，按「檢視並納管」。
4. 確認畫面列出偵測到的格式與內容。有要逐一勾選確認的項目就勾完。
5. 按「確認寫入」。

- 納管完，那份會出現在左側清單，狀態是「一致」。
- 納管不會改動檔案內容。一次一份。
- 再按「納管」時，會從最上層目錄開始。
- 確認畫面寫「語法錯誤」時，見說明頁「確認畫面寫『語法錯誤』時」。

### 2. 修改並儲存：改一個參數，讓機器上的檔案真的變
1. 在左側清單雙擊那份設定檔（或選好按 Enter），右邊出現參數欄位表。
2. 改值，按「儲存」。這時只是**草稿**，機器上的檔案還沒變。
3. 按標題列的「進版」（按鈕上的數字是待進版的份數）。草稿全是你自己存的時候，按下就直接完成，不會再問。

進版後，「來源值」那一欄會變成新的值，機器上的檔案也改好了，並留下一筆變更紀錄。

### 3. 輸入錯誤時：照欄位旁的說明修正
- 值的格式不對時（例如整數欄位填了小數），那一列旁邊會**馬上**出現紅字，說哪裡不對、要怎麼改。
- 這時「儲存」按不下去。照紅字把值改對，紅字消失後再按「儲存」。
- 其他地方的錯誤訊息，也都會寫出發生了什麼、在哪裡、下一步怎麼做；照著做即可。

### 4. 查看歷史並退版
1. 打開那份設定檔，按「歷史」。
2. 預設只列「只看內容變更」。要看到最早的「納入管理」那一筆，按「全部」。
3. 點一筆，右邊列出**那一次改了什麼**。
4. 找到要回去的那一筆，按「退回此版本」。確認框會逐項列出「目前 → 退回後」，確認。

- **退回是讓內容回到那一筆完成之後的樣子，不是撤銷那一筆。** 想回到某次修改之前，要選它前面那一筆；第一次修改之前，就是「納入管理」那一筆。
- 退版會留下一筆「退回舊版本」的紀錄，不會抹掉歷史。

### 5. 處理偏離：機器上的檔案被人直接改了
1. 按「檢查差異」。頁面**不會自己重新比對**，有人在系統外改了檔案，要按這個（或重新整理頁面）才看得到。
2. 清單上標「偏離」的那一份，打開後按「檢視差異」，兩邊並排列出差在哪個參數。
3. 決定保留哪一邊，三選一（每一個都會先跳確認框）：
   - 「以來源覆蓋目標」：現場的修改不要了，用系統記得的內容蓋回去。被蓋掉的值不會留紀錄。
   - 「將目標現況納入來源」：現場的修改是對的，把它收進系統。
   - 「先納入、待修正」：先收進來變成草稿，修好之後再進版。

處理完，那一份回到「一致」。

## 開發者文件

目錄結構、測試與檢查、分支與 PR 的規則，以及給後續維護者的說明，見 [`doc/DEVELOPMENT.md`](doc/DEVELOPMENT.md)。

## 目前狀態

**每個模組落地到哪裡、由哪個測試介面觀察，看 `doc/TEST-PLAN.md` 的「覆蓋率審計 →
模組 → 測試介面」表。** 那張表有「狀態」欄，逐列寫著那個模組落地了沒有，
而它是這件事的唯一 owner。

這裡不放第二份。上一份放在這裡的清單過期了——它說 `io/` 與 `api/` 尚未開始，
而那兩層當時都已經有模組合併進來（#98）。兩份寫著同一件事，沒被讀的那份會過期
（ADR-00000024），而讀者無從分辨自己讀到的是哪一份。
