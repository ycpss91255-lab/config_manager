<!--
PR 描述照 AGENTS.md 寫：做了什麼、為什麼、被否決的選項、突變檢查、驗證數字，加上 TDD red；不寫進度，進度記在 issue 的勾選行。
不加署名、不放本機路徑。這些說明寫在 HTML 註解裡，送出後不顯示，可以留著也可以刪掉。
-->

Closes #<issue 編號>

<!--
上面那一行用關閉關鍵字綁一張本 repo 還沒完成的 issue，只綁一張；標題不寫關閉關鍵字。
其他相關的 issue 直接寫編號，不要接關閉關鍵字。
-->

## 做了什麼

## 為什麼

## 被否決的選項

## 突變檢查

<!-- 把規格針對的規則從程式裡拿掉或改壞，確認那條規格會轉紅：改了哪裡、在哪一輪執行、紅在哪一條。沒做就寫明沒做與原因。 -->

## 驗證數字

<!-- 驗收證據以 GitHub CI 為準，本機的結果不算。各項各自要通過，分開寫結果，不合併成「CI 綠」。 -->

- 受測 head：
- CI run：
- [ ] pytest：看 CI 的 unit-integration、api、web-e2e 各段的 `specs` 步驟（`./script/test.sh --part`）
- [ ] bats：看 CI 的 bats job 的 `specs` 步驟
- [ ] 覆蓋率門檻：看 CI 的 coverage job（`./script/test.sh --part gate` 交給 `script/coverage_gate.sh`）與它 Job Summary 的四層數字；各層下限寫在 `pyproject.toml`
- [ ] 驗收報表：看 CI 的 acceptance job（`script/acceptance.sh --target --gate automated`）；報表另列的人工待驗項目沒有因此驗過
- 限定：<!-- 只在哪個環境驗過、哪些沒驗 -->

## TDD red

<!-- 放這個 PR 自己的 pull_request 執行連結，另寫失敗的是哪一條新規格、預期的失敗原因、對應哪個 commit 主旨。只改文件的 PR 怎麼寫，見 AGENTS.md「TDD red 的寫法」。 -->

## 自查清單

<!-- 工具擋得到的由 CI 擋；這裡是工具擋不到、由作者自評的部分。不適用的項目寫明原因。 -->

- [ ] 單一關注點：只做綁定的那一張 issue，沒有夾帶別的改動（標題與 commit 主旨的編號數由 single-task 擋，內容是不是只有一件事要在這裡自評）
- [ ] 控制流深度：本 PR 新增或修改的 Python 與 Shell 程式，控制流巢狀不超過 3 層（只算函式內的 if、for、while、try、with、match；函式本身、elif、推導式、lambda 不算）
- [ ] 提前返回：參數檢驗與前置防呆先處理、不成立就提前返回，不把主流程包在多層巢狀的 if／else 裡
- [ ] 放寬門檻：改了檢查的閾值，或加了 noqa、disable 這類豁免時，在「為什麼」寫明理由
- [ ] 新的測試介面：新增測試介面時，描述引用取得確認的那張 issue
- [ ] 架構邊界：以非 root 執行、不加 privileged 或 capability；不改動主機環境（不裝軟體、不建服務、不寫 sudoers、不改系統設定）與無關的設定
