<template>
  <div class="ui-page">
    <div class="ui-head">
      <h1>模型接入</h1>
      <span class="sub">导入模型，并把合适的工作分配给合适的模型</span>
      <span class="grow" />
      <button class="ui-btn" :disabled="loading || callsLoading" @click="refreshCurrent">刷新</button>
    </div>

    <section ref="xsPanelRef" class="xs-connect">
      <header class="xs-connect-head">
        <img class="xs-mark" :src="XINGSUAN_LOGO" alt="" aria-hidden="true" width="40" height="40" />
        <div class="xs-connect-copy">
          <h2>用星算AI 账号登录，模型自动接进来</h2>
          <p>
            登录后平台用这一次登录换到该账号的访问密钥，导入账号下全部模型，逐个检测能不能读文字、看图、读视频，
            再把通过检测的模型自动填进「文字分析」「封面判类」「视频理解」。请求地址和 API Key 都由平台处理，
            这里只需要邮箱和密码。
          </p>
        </div>
        <div class="xs-head-actions">
          <!-- 没有星算账号的人第一步是注册，不是登录。把它做成按钮放在最显眼的位置，
               而不是藏在官网首页的某个角落。 -->
          <a class="ui-btn sm" :href="XINGSUAN_REGISTER" target="_blank" rel="noopener noreferrer">
            立即注册
          </a>
          <a class="xs-home" :href="XINGSUAN_HOME" target="_blank" rel="noopener noreferrer">
            星算AI 官网 <el-icon><TopRight /></el-icon>
          </a>
        </div>
      </header>

      <!-- 已经接入过就先把「账号 + 余额 + 充值」摆在最前面：用户回到这一页最先想知道
           的不是怎么再登录一次，而是「我还有多少钱、怎么充」。 -->
      <section v-if="xingsuanProvider" class="xs-account">
        <span class="xs-account-flag">星算账号已接入</span>
        <span class="xs-account-name" :title="xingsuanProvider.name">{{ xingsuanProvider.name }}</span>
        <div class="xs-account-money">
          <span class="label">余额</span>
          <span
            class="value"
            :class="{ stale: xingsuanProvider.balance_error && xingsuanProvider.balance_amount != null }"
            :title="balanceTitle(xingsuanProvider)"
          >
            {{ refreshingBalance === xingsuanProvider.id ? '刷新中…' : fmtBalance(xingsuanProvider) }}
          </span>
          <span v-if="xingsuanProvider.balance_error" class="metric-flag" :title="xingsuanProvider.balance_error">
            {{ xingsuanProvider.balance_amount == null ? '未取到' : '上次' }}
          </span>
          <span v-else-if="xingsuanProvider.balance_updated_at" class="xs-account-time">
            {{ fmtBalanceTime(xingsuanProvider) }}
          </span>
        </div>
        <div class="xs-account-actions">
          <button
            class="ui-btn sm ghost"
            :disabled="refreshingBalance === xingsuanProvider.id"
            @click="refreshBalance(xingsuanProvider)"
          >
            刷新余额
          </button>
          <a
            class="ui-btn sm"
            :href="XINGSUAN_WALLET"
            target="_blank"
            rel="noopener noreferrer"
            title="在新标签页打开星算AI 的余额与充值页"
          >
            充值 <el-icon><TopRight /></el-icon>
          </a>
        </div>
      </section>
      <p v-if="xingsuanProvider" class="xs-account-note">
        充值与账单在星算官网完成。平台不保存星算的登录态，所以那边可能需要你先登录一次；余额数字是平台上次查到的结果，点「刷新余额」重新查。
      </p>

      <form v-if="xsFormOpen" class="xs-connect-form" @submit.prevent="loginXingsuan">
        <div class="xs-field">
          <label for="xs-account-email">星算邮箱</label>
          <el-input
            id="xs-account-email"
            ref="xsEmailRef"
            v-model="xsAccount.email"
            placeholder="登录 xsai5.xyz 的邮箱"
            autocomplete="username"
          />
        </div>
        <div class="xs-field">
          <label for="xs-account-password">密码</label>
          <el-input
            id="xs-account-password"
            v-model="xsAccount.password"
            type="password"
            show-password
            autocomplete="current-password"
          />
        </div>
        <button type="submit" class="ui-btn primary xs-submit" :disabled="xsLoggingIn">
          {{ xsLoggingIn ? '登录中…' : '一键启用' }}
        </button>
        <div v-if="xsCaptcha" class="xs-field xs-captcha-field">
          <label for="xs-account-captcha">图形验证码</label>
          <div class="xs-captcha-row">
            <img :src="xsCaptcha.image_data_url" alt="图形验证码" />
            <el-input id="xs-account-captcha" v-model="xsAccount.captcha_code" placeholder="填图里的字符" />
          </div>
        </div>
      </form>

      <p v-if="xsLoginMessage" class="xs-connect-msg" :class="{ err: xsLoginFailed }">{{ xsLoginMessage }}</p>

      <footer class="xs-connect-foot">
        <span class="hint">
          密码只用于这一次登录，不保存、不写日志；平台保存的是星算按账号下发的密钥密文。
          换账号重新登录会把该供应商的模型清单覆盖成当前账号的，仍被工作分配引用的旧模型只停用、不删除。
        </span>
        <div class="xs-foot-actions">
          <!-- 已经接入过的人不该每次进页面都面对一张空登录表单：
               默认收起，要换账号时才展开。 -->
          <button v-if="xingsuanProvider && !xsFormOpen" class="ui-btn sm ghost" @click="openAccountForm">
            换账号或重新登录
          </button>
          <button v-if="xingsuanProvider && xsFormOpen" class="ui-btn sm ghost" @click="xsFormOpen = false">
            收起
          </button>
        </div>
      </footer>
    </section>

    <section class="vision-strip" role="note">
      <span class="vision-mark" aria-hidden="true"><el-icon><View /></el-icon></span>
      <div class="vision-copy">
        <strong>视频理解需要能直接读视频的模型；爆款拆解只需要强文本模型</strong>
        <span>系统把整段视频通过模型的视频输入接口送入，不做图片抽帧：抽帧只看到几张静帧，读不出节奏、镜头切换和画面里的文字，而拆解要的正是这些。爆款拆解本身不接触视频画面，它读的是转录和视频理解产出的结构化描述，所以可以单独分配一个文字能力更强的模型。</span>
      </div>
      <span class="vision-note">视频输入已验证：Qwen3.8 Flash、Gemini 3.8 Flash</span>
    </section>

    <div class="ui-tabs">
      <button class="ui-tab" :class="{ on: tab === 'models' }" @click="tab = 'models'">已导入模型</button>
      <button class="ui-tab" :class="{ on: tab === 'assignments' }" @click="tab = 'assignments'">工作分配</button>
      <button class="ui-tab" :class="{ on: tab === 'calls' }" @click="switchCalls">调用审计</button>
    </div>

    <section v-if="setupState && (!setupState.ready || setupState.unverified_work_types?.length) && tab !== 'calls'" class="setup-strip" role="status">
      <el-icon><WarningFilled /></el-icon>
      <div class="setup-copy">
        <strong>{{ setupState.title }}</strong>
        <span>{{ setupHint(setupState) }}</span>
      </div>
      <button
        class="ui-btn sm primary"
        :disabled="setupActionBusy"
        :aria-busy="setupActionBusy"
        @click="runSetupAction(setupState.action)"
      >
        {{ setupActionBusy ? '处理中…' : setupActionLabel(setupState.action) }}
      </button>
    </section>

    <template v-if="tab === 'models'">
      <section
        v-if="legacyStatus && (legacyStatus.needs_api_key || legacyStatus.pending_validation.length)"
        class="legacy-strip"
        :class="{ warn: legacyStatus.needs_api_key || legacyStatus.pending_validation.length }"
      >
        <el-icon><WarningFilled /></el-icon>
        <span>{{ legacyStatus.message }}</span>
        <span v-if="legacyStatus.pending_validation.length" class="hint">待检测工作：{{ legacyStatus.pending_validation.map(workTitle).join('、') }}</span>
        <span v-if="legacyStatus.needs_api_key" class="hint">旧配置缺少访问密钥，请重新添加供应商。</span>
      </section>
      <div class="ui-bar">
        <button class="ui-btn" @click="openAdd">接入其他模型供应商</button>
        <button class="ui-btn" @click="openProviders">供应商管理</button>
        <span class="grow" />
        <span class="ui-badge">共 {{ models.length }} 个模型</span>
        <span class="ui-badge ok">已启用 {{ models.filter((m) => m.enabled).length }}</span>
      </div>

      <section class="ui-panel" v-loading="loading">
        <div v-if="!loading && !models.length" class="ui-empty">
          <div class="big">还没有接入模型</div>
          <p>用邮箱和密码登录星算AI，模型会自动导入并按开源能力表标注能力，不用填请求地址或 API Key。</p>
          <div class="empty-actions">
            <button class="ui-btn primary" @click="focusAccountLogin">用星算AI 账号一键启用</button>
            <button class="ui-btn" @click="openAdd">改用其他供应商</button>
          </div>
        </div>
        <div v-else class="ui-table-scroll">
        <table class="ui-table">
          <thead>
            <tr>
              <th>模型</th>
              <th style="width: 170px">供应商</th>
              <th style="width: 230px">能力</th>
              <th style="width: 200px">当前工作</th>
              <th style="width: 110px">状态</th>
              <th style="width: 220px; text-align: right">操作</th>
            </tr>
          </thead>
          <tbody>
            <template v-for="row in models" :key="row.id">
              <tr class="clickable" @click="toggleExpand(row.id)">
                <td>
                  <!-- 厂商标志放在模型名前：44 行两行文字时，左列是唯一能扫读的锚点，
                       一列图标扫过去就知道哪几家在用，不必逐行读 model_key。
                       尺寸用 lg（28px）而不是默认的 22px：22px 下 DeepSeek 的鲸鱼、
                       MiniMax 的 M、Moonshot 的 K 会糊成一团墨点（1:1 像素实测），
                       28px 才认得出。行高 81px，放大不占额外空间。 -->
                  <div class="model-cell">
                    <VendorMark :model-key="row.model_key" size="lg" />
                    <div class="model-cell-text">
                      <div class="strong">{{ row.display_name || row.model_key }}</div>
                      <div class="mono dim">{{ row.model_key }}</div>
                    </div>
                  </div>
                </td>
                <td>{{ row.provider_name }}</td>
                <td>
                  <template v-if="row.provider_enabled === false">
                    <span class="ui-badge warn">供应商停用，能力暂不可用</span>
                  </template>
                  <template v-else>
                    <span
                      v-for="cap in capabilityTags(row)"
                      :key="cap.key"
                      class="ui-badge"
                      :class="cap.className"
                      :title="cap.title"
                      style="margin: 2px 4px 2px 0"
                    >
                      {{ cap.label }}
                    </span>
                  </template>
                </td>
                <td>{{ row.provider_enabled === false ? '供应商停用，不参与分配' : workLabels(row.assigned_work_types) }}</td>
                <td>
                  <span v-if="row.provider_enabled === false" class="ui-badge warn">供应商已停用</span>
                  <span v-else class="ui-badge" :class="probeClass(row.probe_status)">{{ probeLabel(row.probe_status) }}</span>
                </td>
                <td style="text-align: right">
                  <button class="ui-btn sm ghost" @click.stop="toggleExpand(row.id)">{{ expanded.has(row.id) ? '收起' : '详情' }}</button>
                  <button
                    class="ui-btn sm"
                    :disabled="row.probe_status === 'testing' || probeBusy"
                    :aria-busy="probingRowId === row.id"
                    @click.stop="probe(row)"
                  >{{ probingRowId === row.id ? '检测中…' : '实测' }}</button>
                  <button
                    class="ui-btn sm"
                    :disabled="modelBusy === row.id"
                    :aria-busy="modelBusy === row.id"
                    @click.stop="toggleEnabled(row)"
                  >{{ row.enabled ? '停用' : '启用' }}</button>
                  <button
                    class="ui-btn sm danger"
                    :disabled="modelBusy === row.id"
                    :aria-busy="modelBusy === row.id"
                    @click.stop="removeModel(row)"
                  >删除</button>
                </td>
              </tr>
              <tr v-if="expanded.has(row.id)" class="detail-row">
                <td colspan="6">
                  <div class="model-detail">
                    <div>
                      <b>协议</b>
                      <span>{{ row.protocol || '—' }}</span>
                      <span class="dim">（{{ protocolSourceLabel(row) }}）</span>
                    </div>
                    <div class="protocol-pick">
                      <label>协议设置</label>
                      <el-select
                        :model-value="row.protocol_override || 'inherit'"
                        size="small"
                        style="width: 200px"
                        :disabled="modelBusy === row.id"
                        @change="(v: string) => setModelProtocol(row, v)"
                      >
                        <el-option label="跟随供应商（默认）" value="inherit" />
                        <el-option label="OpenAI 兼容" value="openai" />
                        <el-option label="Anthropic 原生" value="anthropic" />
                        <el-option label="Gemini 原生" value="gemini" />
                      </el-select>
                      <span class="dim">选择后需重新检测</span>
                    </div>
                    <div><b>Base URL</b>{{ row.provider_base_url || '—' }}</div>
                    <div><b>检测结果</b>{{ row.probe_error || '暂无错误' }}</div>
                    <div><b>最近检测</b>{{ fmt(row.probed_at) }}</div>
                    <div><b>导入方式</b>通过供应商导入</div>
                    <div v-if="staleMessage(row)"><b>能力状态</b>{{ staleMessage(row) }}</div>
                    <div v-if="row.capabilities?.video?.source === 'manual_override'"><b>手工标记</b>未实测，运行失败时会照常记录</div>
                    <div v-else-if="canManuallyMarkVideo(row)"><b>视频能力</b><button class="ui-btn sm ghost" :disabled="modelBusy === row.id" @click.stop="markVideoCapability(row)">手工标记为支持视频</button></div>
                  </div>
                </td>
              </tr>
            </template>
          </tbody>
        </table>
        </div>
      </section>
    </template>

    <template v-else-if="tab === 'assignments'">
      <!-- 加工类槽位：素材进来后按顺序跑，产出写回素材字段。 -->
      <h2 class="group-head">加工工作</h2>
      <p class="group-note">素材下载完成后按顺序执行，结果写回素材（摘要、分类、理解报告）。留空即这一步不运行，不会报错。</p>
      <div class="assignment-grid" v-loading="loading">
        <section v-for="item in processingAssignments" :key="item.work_type" class="ui-panel assignment-card">
          <div class="ui-panel-head">
            <div>
              <h2>{{ workTitle(item.work_type) }}</h2>
              <div class="hint">{{ workHint(item.work_type) }}</div>
            </div>
            <span class="grow" />
            <span class="ui-badge" :class="assignmentBadge(item).tone">{{ assignmentBadge(item).text }}</span>
          </div>
          <div class="ui-panel-body assignment-body">
            <p v-if="item.work_type === 'video_understanding'" class="vision-hint">
              仅列出通过「视频序列检测」的模型：要能按时间顺序读到画面变化，还要读出画面里的文字。只做低清抽帧或只能读图片的模型检测不通过。
            </p>
            <!-- 留空是一种正式选择，不是漏配：选「留空」= 这一步不运行，既不会
                 去调模型，也不会被记成失败。 -->
            <div v-if="canLeaveEmpty(item)" class="leave-empty">
              <span class="ui-seg">
                <button
                  :class="{ on: !isEmpty(item.work_type) }"
                  @click="useModel(item.work_type)"
                >指定模型</button>
                <button
                  :class="{ on: isEmpty(item.work_type) }"
                  @click="leaveEmpty(item.work_type)"
                >留空（不运行）</button>
              </span>
              <span class="leave-empty-note">
                {{ isEmpty(item.work_type) ? emptyReason(item) : '选好模型后保存即生效。' }}
              </span>
            </div>
            <template v-if="!isEmpty(item.work_type) || !canLeaveEmpty(item)">
              <label>主模型</label>
              <el-select
                v-model="draft[item.work_type].primary_model_id"
                clearable
                :placeholder="emptyHint(item)"
                style="width: 100%"
              >
                <el-option v-for="m in candidates(item.work_type)" :key="m.id" :label="modelLabel(m)" :value="m.id">
                  <span class="opt-row">
                    <VendorMark :model-key="m.model_key" size="sm" :quiet="false" />
                    <span>{{ modelLabel(m) }}</span>
                  </span>
                </el-option>
              </el-select>
              <label>备用模型（可选）</label>
              <el-select
                v-model="draft[item.work_type].fallback_model_id"
                clearable
                placeholder="不用备用模型"
                style="width: 100%"
              >
                <el-option v-for="m in candidates(item.work_type)" :key="m.id" :label="modelLabel(m)" :value="m.id">
                  <span class="opt-row">
                    <VendorMark :model-key="m.model_key" size="sm" :quiet="false" />
                    <span>{{ modelLabel(m) }}</span>
                  </span>
                </el-option>
              </el-select>
              <p v-if="item.work_type === 'video_understanding'" class="hint">主模型失败时自动尝试备用模型；两个都必须具备视觉能力。</p>
              <p v-else class="hint">主模型失败时自动尝试备用模型，失败原因会保留。</p>
              <!-- 当前生效的模型带厂商标志：「视频理解用的是 Gemini」这种信息
                   以前只能靠读模型名猜，读名字正是这里出错代价最大的一步。 -->
              <div v-if="savedModels(item).length" class="saved-models">
                <span class="saved-label">当前生效</span>
                <span v-for="m in savedModels(item)" :key="m.id" class="saved-chip" :class="m.role">
                  <VendorMark :model-key="m.model_key" size="sm" :quiet="false" />
                  <span class="saved-name">{{ m.name }}</span>
                  <span class="saved-role">{{ m.role === 'primary' ? '主' : '备' }}</span>
                </span>
              </div>
            </template>
            <p
              v-if="item.work_type === 'video_understanding' && !isEmpty(item.work_type) && !candidates(item.work_type).length"
              class="vision-empty"
            >
              暂无通过视频检测的模型。请先在「已导入模型」中接入模型并点「检测」；检测会用一段带文字的三色序列视频验证它是否真的按时间读视频。
            </p>
            <div v-if="item.legacy_pending_validation" class="legacy-assignment">
              <span class="ui-badge warn">旧配置待检测</span>
              <button
                v-if="item.primary_model"
                class="ui-btn sm"
                :disabled="item.primary_model.probe_status === 'testing' || probeBusy"
                :aria-busy="probingRowId === item.primary_model.id"
                @click="probe(item.primary_model)"
              >{{ probingRowId === item.primary_model.id ? '检测中…' : '检测主模型' }}</button>
            </div>
            <button
              class="ui-btn primary"
              :disabled="assignmentSaving"
              :aria-busy="savingWork === item.work_type"
              @click="saveAssignment(item.work_type)"
            >{{ savingWork === item.work_type ? '保存中…' : '保存' }}</button>
          </div>
        </section>
      </div>
      <div class="ui-bar">
        <button class="ui-btn" :disabled="recommendBusy" :aria-busy="recommendBusy" @click="recommend">
          {{ recommendBusy ? '处理中…' : '恢复自动推荐' }}
        </button>
        <span class="hint">只会补空槽位，不覆盖你已经选好的模型。</span>
      </div>

      <!-- 检索类槽位：素材不动，只在用户主动搜索时被调用。
           单独成组而不是混在上面那张网格里，是因为这两件事的**后果完全不同**：
           加工类不配 = 少了加工结果；检索类不配 = 少了素材库里的一个搜索入口，
           其余功能一切照常。混在一起会让人以为不配就没有素材了。 -->
      <h2 class="group-head">素材库检索</h2>
      <p class="group-note">
        这两项不给素材加工任何东西，只让素材库能「按意思搜」。素材本身不需要重建，索引另外点一次「建立索引」。
      </p>
      <div class="assignment-grid">
        <section v-for="item in retrievalAssignments" :key="item.work_type" class="ui-panel assignment-card">
          <div class="ui-panel-head">
            <div>
              <h2>{{ workTitle(item.work_type) }}</h2>
              <div class="hint">{{ workHint(item.work_type) }}</div>
            </div>
            <span class="grow" />
            <span class="ui-badge" :class="assignmentBadge(item).tone">{{ assignmentBadge(item).text }}</span>
          </div>
          <div class="ui-panel-body assignment-body">
            <!-- 「这个模块是干什么的」直接写在卡片上，不靠点开详情才知道。
                 用户在这之前完全没有渠道了解到嵌入/重排模型的用途。 -->
            <p v-if="item.missing_capability_note" class="role-note">
              {{ item.missing_capability_note }}
            </p>
            <div v-if="canLeaveEmpty(item)" class="leave-empty">
              <span class="ui-seg">
                <button :class="{ on: !isEmpty(item.work_type) }" @click="useModel(item.work_type)">指定模型</button>
                <button :class="{ on: isEmpty(item.work_type) }" @click="leaveEmpty(item.work_type)">不用</button>
              </span>
              <span class="leave-empty-note">
                {{ isEmpty(item.work_type) ? '不用：对应能力在素材库中不出现，其他功能不受影响。' : '选好模型后保存即生效。' }}
              </span>
            </div>
            <template v-if="!isEmpty(item.work_type) || !canLeaveEmpty(item)">
              <label>主模型</label>
              <el-select
                v-model="draft[item.work_type].primary_model_id"
                clearable
                :placeholder="emptyHint(item)"
                style="width: 100%"
              >
                <el-option v-for="m in candidates(item.work_type)" :key="m.id" :label="modelLabel(m)" :value="m.id">
                  <span class="opt-row">
                    <VendorMark :model-key="m.model_key" size="sm" :quiet="false" />
                    <span>{{ modelLabel(m) }}</span>
                  </span>
                </el-option>
              </el-select>
              <label>备用模型（可选）</label>
              <el-select
                v-model="draft[item.work_type].fallback_model_id"
                clearable
                placeholder="不用备用模型"
                style="width: 100%"
              >
                <el-option v-for="m in candidates(item.work_type)" :key="m.id" :label="modelLabel(m)" :value="m.id">
                  <span class="opt-row">
                    <VendorMark :model-key="m.model_key" size="sm" :quiet="false" />
                    <span>{{ modelLabel(m) }}</span>
                  </span>
                </el-option>
              </el-select>
              <p v-if="!candidates(item.work_type).length" class="vision-empty">
                没有可用的{{ workTitle(item.work_type) }}模型。这类型号不吃对话请求，能力表把它们标成
                「非对话模型」是正常的；星算账号登录时已一并导入
                <code>qwen3-embedding-8b</code> 与 <code>qwen3-reranker-8b</code>，
                用别家供应商则需要先导入对应的向量 / 重排型号。
              </p>
              <div v-if="savedModels(item).length" class="saved-models">
                <span class="saved-label">当前生效</span>
                <span v-for="m in savedModels(item)" :key="m.id" class="saved-chip" :class="m.role">
                  <VendorMark :model-key="m.model_key" size="sm" :quiet="false" />
                  <span class="saved-name">{{ m.name }}</span>
                  <span class="saved-role">{{ m.role === 'primary' ? '主' : '备' }}</span>
                </span>
              </div>
            </template>
            <button
              class="ui-btn primary"
              :disabled="assignmentSaving"
              :aria-busy="savingWork === item.work_type"
              @click="saveAssignment(item.work_type)"
            >{{ savingWork === item.work_type ? '保存中…' : '保存' }}</button>
          </div>
        </section>
      </div>
    </template>

    <template v-else>
      <div class="ui-bar call-filters">
        <el-select v-model="callFilters.work_type" clearable placeholder="全部工作" style="width: 150px" @change="reloadCalls">
          <el-option v-for="(label, key) in workNames" :key="key" :label="label" :value="key" />
        </el-select>
        <el-select v-model="callFilters.status" clearable placeholder="全部状态" style="width: 140px" @change="reloadCalls">
          <el-option label="调用中" value="running" />
          <el-option label="成功" value="ok" />
          <el-option label="失败" value="error" />
        </el-select>
        <el-select v-model="callFilters.model_id" clearable filterable placeholder="全部模型" style="width: 210px" @change="reloadCalls">
          <el-option v-for="m in models" :key="m.id" :label="m.display_name || m.model_key" :value="m.id" />
        </el-select>
        <el-input v-model="callFilters.asset_id" clearable placeholder="素材 ID" style="width: 120px" @keyup.enter="reloadCalls" />
        <button class="ui-btn sm" :disabled="callsLoading" @click="reloadCalls">查询</button>
        <span class="grow" />
        <span class="ui-badge call-total">共 {{ callTotal }} 条调用</span>
      </div>

      <section class="ui-panel" v-loading="callsLoading">
        <div v-if="!callsLoading && !calls.length" class="ui-empty">
          <div class="big">还没有模型调用记录</div>
          <p>模型完成一次真实调用后，这里会记录模型、状态、耗时和原始报错。</p>
        </div>
        <div v-else class="ui-table-scroll">
        <table class="ui-table">
          <thead>
            <tr>
              <th>时间</th>
              <th style="width: 130px">工作</th>
              <th style="width: 240px">模型</th>
              <th style="width: 150px">素材</th>
              <th style="width: 110px">角色</th>
              <th style="width: 100px">状态</th>
              <th style="width: 90px">耗时</th>
              <th style="width: 105px; text-align: right">操作</th>
            </tr>
          </thead>
          <tbody>
            <template v-for="row in calls" :key="row.id">
              <tr class="clickable" @click="toggleCall(row.id)">
                <td class="mono">{{ fmt(row.created_at) }}</td>
                <td>{{ callWorkLabel(row) }}</td>
                <td>
                  <div class="strong">{{ row.model_key || '未记录模型' }}</div>
                  <div class="dim">{{ row.provider_name || '供应商已删除' }}</div>
                </td>
                <td>
                  <template v-if="row.asset_id">
                    <div class="strong">{{ row.asset_title || `素材 #${row.asset_id}` }}</div>
                    <div class="mono dim">ID {{ row.asset_id }}</div>
                  </template>
                  <span v-else class="dim">未关联素材</span>
                </td>
                <td><span class="ui-badge" :class="row.role === 'fallback' ? 'acc' : ''">{{ row.role === 'fallback' ? '备用模型' : '主模型' }}</span></td>
                <td><span class="ui-badge" :class="callClass(row.status)">{{ callStatusLabel(row.status) }}</span></td>
                <td class="mono">{{ fmtDuration(row.duration_ms) }}</td>
                <td style="text-align: right"><button class="ui-btn sm ghost" @click.stop="toggleCall(row.id)">{{ expandedCalls.has(row.id) ? '收起' : '详情' }}</button></td>
              </tr>
              <tr v-if="expandedCalls.has(row.id)" class="detail-row">
                <td colspan="8">
                  <!-- 展开区只回答两个问题：「这次调用花了多少」「出错时到底错在哪」。
                       供应商原始报文不上来——它动辄八百多字，铺开就是一整屏
                       （实测 862 字 JSON 在 339px 列里撑出 402px 高，整行 648px，
                       900px 的屏直接被一条记录占满）。原始报文留在「原始数据」里，
                       要看的时候再展开。 -->
                  <div class="call-detail">
                    <div class="call-scan">
                      <!-- 左栏：token 用量。三档数字并排，只保留输入/输出两个「花在哪」，
                           总计作为最右的合计，缓存与推理是子集只做脚注，不单独占数字位。 -->
                      <div class="call-usage" v-if="callUsage(row).length">
                        <div v-for="u in callUsage(row)" :key="u.key" class="call-metric">
                          <span class="call-metric-label">{{ u.label }}</span>
                          <span class="call-metric-value">{{ formatTokens(u.value) }}</span>
                          <span v-if="u.hint" class="call-metric-hint">{{ u.hint }}</span>
                        </div>
                      </div>
                      <span v-else class="call-usage-missing">
                        这次调用没返回用量{{ row.status === 'error' ? '（失败调用通常没有）' : '（上游未给）' }}
                      </span>

                      <!-- 右栏：事实 + 取证。事实成对排列，取证默认收起。 -->
                      <div class="call-side">
                        <dl class="call-facts">
                          <div><dt>耗时</dt><dd>{{ fmtDuration(row.duration_ms) }}</dd></div>
                          <div><dt>HTTP</dt><dd>{{ row.http_status ?? '—' }}</dd></div>
                          <div><dt>操作</dt><dd>{{ row.operation || '—' }}</dd></div>
                          <div><dt>结束</dt><dd>{{ row.finished_at ? fmt(row.finished_at) : '尚未完成' }}</dd></div>
                          <div v-if="row.error_class"><dt>错误分类</dt><dd>{{ row.error_class }}</dd></div>
                          <div><dt>分组</dt><dd class="mono">{{ row.attempt_group_id }}</dd></div>
                          <div v-if="row.job_id"><dt>任务</dt><dd class="mono">#{{ row.job_id }}</dd></div>
                        </dl>

                        <!-- 取证层：原始 usage 报文。默认收起，需要复核计费时才打开。
                             用原生 details 而不是 el-collapse：后者没在 main.ts 里注册，
                             按需引入的工程里直接写标签等于渲染一个未知元素，折叠失效、
                             原文照样铺满（实测就是这样）。details 零依赖、语义正确。 -->
                        <details v-if="hasRawUsage(row)" class="call-raw-block">
                          <summary>原始计费用量<span class="call-raw-len">{{ rawUsageLength(row) }} 字</span></summary>
                          <pre class="call-raw">{{ rawUsageText(row) }}</pre>
                        </details>
                      </div>
                    </div>

                    <!-- 失败时先把结论说清，再让人决定要不要读全文。 -->
                    <div v-if="row.error_message" class="call-failure">
                      <div class="call-failure-head">
                        <span class="call-failure-tag">报错</span>
                        <span class="call-failure-headline">{{ errorHeadline(row.error_message) }}</span>
                      </div>
                      <details v-if="row.error_message.length > 80" class="call-raw-block">
                        <summary>查看完整报错<span class="call-raw-len">{{ row.error_message.length }} 字</span></summary>
                        <pre class="call-raw">{{ row.error_message }}</pre>
                      </details>
                    </div>

                    <div class="call-group" v-if="groupCalls(row)?.length">
                      <b>同一次业务调用</b>
                      <div class="call-group-row" v-for="item in groupCalls(row)" :key="item.id">
                        <span class="ui-badge" :class="item.role === 'fallback' ? 'acc' : ''">{{ item.role === 'fallback' ? '备用' : '主' }}</span>
                        <span class="mono">{{ item.model_key }}</span>
                        <span class="ui-badge" :class="callClass(item.status)">{{ callStatusLabel(item.status) }}</span>
                        <span class="hint">{{ item.error_class || '无错误分类' }}</span>
                      </div>
                    </div>
                  </div>
                </td>
              </tr>
            </template>
          </tbody>
        </table>
        </div>
      </section>

      <div class="ui-bar call-pager">
        <PagedBar
          :page="callPage"
          :page-size="callLimit"
          :total="callTotal"
          :disabled="callsLoading"
          @change="changeCallPage"
        />
      </div>
    </template>

    <el-dialog v-model="addDialog" title="接入模型供应商" width="720px" :close-on-click-modal="false">
      <div class="step-body">
        <label>供应商</label>
        <el-select v-model="providerPreset" style="width: 100%" @change="applyPreset">
          <el-option v-for="p in presets" :key="p.key" :label="p.label" :value="p.key" />
        </el-select>

        <section v-if="providerPreset === 'xingsuan'" class="xs-redirect">
          <p>
            星算AI 不需要填请求地址和密钥，它在页顶用账号登录：模型和密钥由平台自动接进来，
            检测通过后自动分配。这里只用于接入其他供应商。
          </p>
          <div class="ui-bar">
            <button class="ui-btn primary" @click="backToAccountLogin">去上面用账号登录</button>
          </div>
        </section>

        <template v-else>
          <div class="dialog-grid">
            <div>
              <label>请求地址</label>
              <el-input v-model="provider.base_url" placeholder="https://api.example.com/v1" />
            </div>
            <div>
              <label>请求协议</label>
              <el-select v-model="provider.protocol" style="width: 100%">
                <el-option label="OpenAI 兼容" value="openai" />
                <el-option label="Anthropic 原生" value="anthropic" />
                <el-option label="Gemini 原生" value="gemini" />
              </el-select>
            </div>
          </div>

          <label>API Key</label>
          <el-input v-model="provider.api_key" type="password" show-password placeholder="只保存加密后的密文" />

          <div class="ui-bar" style="margin-top: 4px">
            <button class="ui-btn sm" :disabled="discovering || !provider.api_key.trim()" @click="discover">
              {{ availableModels.length ? '重新拉取模型' : '拉取模型' }}
            </button>
            <span v-if="discoverMessage" class="hint">{{ discoverMessage }}</span>
          </div>

          <div class="model-picker">
            <div class="model-picker-head">
              <el-input v-model="modelSearch" clearable placeholder="搜索模型名" style="width: 220px" />
              <span class="ui-badge">已勾选 {{ selectedModels.length }} / {{ availableModels.length }}</span>
              <span class="grow" />
              <button class="ui-btn sm ghost" :disabled="!availableModels.length" @click="selectAllModels">全选</button>
              <button class="ui-btn sm ghost" @click="selectedModels = []">清空</button>
            </div>
            <div v-if="!availableModels.length" class="model-picker-empty">
              填写请求地址与 API Key 后点「拉取模型」；也可以直接在下面手动输入模型名。
            </div>
            <el-checkbox-group v-else v-model="selectedModels" class="model-picker-list">
              <label v-for="name in filteredModels" :key="name" class="model-picker-row">
                <el-checkbox :value="name" />
                <span class="mono model-name">{{ name }}</span>
              </label>
            </el-checkbox-group>
            <div class="ui-bar" style="margin-top: 10px">
              <el-input v-model="manualModel" placeholder="清单里没有？手动输入模型名后回车" @keyup.enter="addManualModel" />
              <button class="ui-btn sm" @click="addManualModel">添加</button>
            </div>
          </div>

          <el-checkbox v-model="probeVideo" style="margin-top: 12px">
            检测视频能力（会产生极少量调用费用，将检测 {{ selectedModels.length }} 个模型）
          </el-checkbox>
          <p class="hint">
            导入为「覆盖」语义：以本次勾选为准，该供应商名下未勾选的模型会被删除；
            仍被工作分配引用的会先停用，不会静默清掉你的分配。
          </p>
        </template>
      </div>

      <template #footer>
        <button class="ui-btn" @click="addDialog = false">关闭</button>
        <button
          v-if="providerPreset !== 'xingsuan'"
          class="ui-btn primary"
          :disabled="!selectedModels.length || importing"
          @click="submitImport"
        >
          {{ importing ? '导入中…' : '导入' }}
        </button>
      </template>
    </el-dialog>

    <el-dialog v-model="providerDialog" title="供应商管理" width="720px" :close-on-click-modal="false">
      <div v-if="editingProvider" class="step-body">
        <label>名称</label>
        <el-input v-model="providerForm.name" />
        <label>Base URL</label>
        <el-input v-model="providerForm.base_url" />
        <label>默认协议（供应商默认，模型未单独设置时生效）</label>
        <el-select v-model="providerForm.protocol" style="width: 100%">
          <el-option label="OpenAI 兼容" value="openai" />
          <el-option label="Anthropic 原生" value="anthropic" />
          <el-option label="Gemini 原生" value="gemini" />
        </el-select>
        <label>访问密钥（留空则不修改）</label>
        <el-input v-model="providerForm.api_key" type="password" show-password placeholder="只保存加密后的密文" />
        <p class="hint">修改 Base URL 或协议后，该供应商下的模型会标记为需重新检测。</p>
        <div class="ui-bar">
          <button class="ui-btn" @click="editingProvider = null">返回</button>
          <button
            class="ui-btn primary"
            :disabled="savingProvider"
            :aria-busy="savingProvider"
            @click="saveProvider"
          >{{ savingProvider ? '保存中…' : '保存' }}</button>
        </div>
      </div>
      <div v-else v-loading="providerLoading" class="provider-list">
        <div v-if="!providerLoading && !providers.length" class="ui-empty">还没有供应商，接入模型时会自动创建。</div>
        <div v-for="p in providers" :key="p.id" class="provider-row">
          <!-- 星算卡片带官方标志：供应商列表里可能有不止一家，靠文字名扫读太慢，
               一个标志就能让人立刻认出「这行是星算」。别家供应商没有官方资产就不放。 -->
          <img
            v-if="p.preset_key === 'xingsuan'"
            class="provider-logo"
            :src="XINGSUAN_LOGO"
            alt=""
            aria-hidden="true"
            width="28"
            height="28"
          />
          <div class="provider-main">
            <div><b>{{ p.name }}</b><span class="ui-badge" :class="p.enabled ? 'ok' : 'warn'">{{ p.enabled ? '已启用' : '已停用' }}</span></div>
            <div class="mono dim">{{ p.base_url }}</div>
            <div class="hint">密钥 {{ p.has_api_key ? (p.api_key_masked || '已配置') : '未配置' }}</div>
            <div v-if="p.last_test_status" class="hint" :class="{ err: p.last_test_status !== 'ok' }">
              连接测试：{{ p.last_test_status === 'ok' ? '通过' : (p.last_test_error || '失败') }}
            </div>
            <div class="provider-metrics">
              <button
                class="metric"
                :title="balanceTitle(p)"
                :disabled="refreshingBalance === p.id"
                @click="refreshBalance(p)"
              >
                <span class="metric-label">余额</span>
                <span class="metric-value" :class="{ stale: p.balance_error && p.balance_amount != null }">
                  {{ refreshingBalance === p.id ? '刷新中…' : fmtBalance(p) }}
                </span>
                <!-- 刷新失败但还留着上次数字：标注成「上次结果」，不能让红色数字
                     看起来像余额真的变成了这个数，更不能像余额没了。 -->
                <span v-if="p.balance_error" class="metric-flag" :title="p.balance_error">
                  {{ p.balance_amount == null ? '未取到' : '上次' }}
                </span>
              </button>
              <button
                class="metric"
                :title="p.latency_error ? `测速失败：${p.latency_error}` : '点击测延迟（手动）'"
                :disabled="refreshingLatency === p.id"
                @click="refreshLatency(p)"
              >
                <span class="metric-label">延迟</span>
                <span class="metric-value" :class="{ err: p.latency_error }">
                  {{ refreshingLatency === p.id ? '测速中…' : fmtLatency(p) }}
                </span>
              </button>
              <!-- 充值放在余额旁边，不放进右下那排操作按钮：一是语义上它本来就属于
                   「钱」这块，二是那排已经有 5 个按钮，第 6 个会被挤到单独一行，
                   看起来像没对齐的意外。只有星算有充值页，别家不给。 -->
              <a
                v-if="p.preset_key === 'xingsuan'"
                class="metric metric-link"
                :href="XINGSUAN_WALLET"
                target="_blank"
                rel="noopener noreferrer"
                title="在新标签页打开星算AI 的余额与充值页"
              >
                <span class="metric-label">充值</span>
                <span class="metric-value">去官网 <el-icon><TopRight /></el-icon></span>
              </a>
            </div>
          </div>
          <div class="provider-actions">
            <button class="ui-btn sm" :disabled="testingProvider === p.id || providerActionBusy === p.id" @click="testProvider(p)">
              {{ testingProvider === p.id ? '测试中…' : '测试连接' }}
            </button>
            <button class="ui-btn sm" :disabled="discoveringProvider === p.id || providerActionBusy === p.id" @click="discoverProviderModels(p)">
              {{ discoveringProvider === p.id ? '读取中…' : '读取模型' }}
            </button>
            <button class="ui-btn sm" @click="editProvider(p)">编辑</button>
            <button
              class="ui-btn sm"
              :disabled="providerActionBusy === p.id"
              :aria-busy="providerActionBusy === p.id"
              @click="toggleProvider(p)"
            >{{ p.enabled ? '停用' : '启用' }}</button>
            <button
              class="ui-btn sm danger"
              :disabled="providerActionBusy === p.id"
              :aria-busy="providerActionBusy === p.id"
              @click="removeProvider(p)"
            >删除</button>
          </div>
        </div>
        <section v-if="discoveredProviderModels" class="discovered-models">
          <div class="ui-panel-head">
            <h2>模型清单</h2>
            <button class="ui-btn sm ghost" @click="discoveredProviderModels = null">关闭</button>
          </div>
          <p v-if="!discoveredProviderModels.models.length" class="hint">上游没有返回可用模型。</p>
          <div v-else class="model-list">
            <span v-for="name in discoveredProviderModels.models" :key="name" class="ui-badge mono">{{ name }}</span>
          </div>
        </section>
      </div>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { ElMessage } from 'element-plus/es/components/message/index.mjs'
import { ElMessageBox } from 'element-plus/es/components/message-box/index.mjs'
import { TopRight, View, WarningFilled } from '@element-plus/icons-vue'
import { apiCall, apiCallWithMeta, apiErrorMessage } from '../api'
import { useAction } from '../composables/useAction'
import { usePolling } from '../composables/usePolling'
import type { ModelOut, AssignmentOut, SetupStateOut, LegacyMigrationOut } from '../api.generated'
import { formatDateTime } from '../utils/time'
import { normalizeUsage, formatTokens, errorHeadline } from '../utils/usage'
import PagedBar from '../components/PagedBar.vue'
import VendorMark from '../components/VendorMark.vue'

const XINGSUAN_HOME = 'https://xsai5.xyz'
// 钱包页就是星算的「余额 + 充值」页：充值按钮点开的是它自己的充值弹窗。
// 不深链到弹窗（它没有 URL 参数入口），直接落到钱包页，用户一眼能看到余额和「充值」。
const XINGSUAN_WALLET = 'https://xsai5.xyz/wallet.html'
const XINGSUAN_REGISTER = 'https://xsai5.xyz/register.html'
// 星算官方标志（深色底版）。页面是米白纸面，深底版才看得清；浅色底版在
// public/brand/xingsuan-logo-light.png，留给将来的深色主题用。
const XINGSUAN_LOGO = '/brand/xingsuan-logo-dark.png'

const tab = ref<'models' | 'assignments' | 'calls'>('models')
const loading = ref(false)
const probingRowId = ref<number | null>(null)
const modelBusy = ref<number | null>(null)
const savingWork = ref<string | null>(null)
const providerActionBusy = ref<number | null>(null)
const refreshingLatency = ref<number | null>(null)
const models = ref<ModelOut[]>([])
const assignments = ref<AssignmentOut[]>([])
const setupState = ref<SetupStateOut | null>(null)
const legacyStatus = ref<LegacyMigrationOut | null>(null)
const expanded = reactive(new Set<number>())

const calls = ref<any[]>([])
const callsLoading = ref(false)
const callTotal = ref(0)
const callLimit = 50
const callOffset = ref(0)
const callPage = computed(() => Math.floor(callOffset.value / callLimit) + 1)
const expandedCalls = reactive(new Set<number>())
const callGroups = reactive<Record<string, any[]>>({})
const callGroupLoading = reactive(new Set<string>())
const callFilters = reactive<{ work_type: string; status: string; model_id: number | null; asset_id: string }>({
  work_type: '',
  status: '',
  model_id: null,
  asset_id: '',
})

const addDialog = ref(false)
const providerPreset = ref('xingsuan')
const xsAccount = reactive({ email: '', password: '', captcha_code: '' })
const xsCaptcha = ref<{ id: string; image_data_url: string } | null>(null)
const xsLoginMessage = ref('')
const xsLoginFailed = ref(false)
// 已接入过星算账号的人，进页面先看余额和充值，不该先看一张空登录表单。
// 没有接入过（第一次来）就默认展开——那时登录就是唯一要做的事。
const xsFormOpen = ref(true)
// 星算账号登录是主入口（页顶常驻），所以它不再依赖「接入模型供应商」弹窗存在。
// 这两个 ref 只用于登录被拦下时把焦点送回去：用户点了按钮却什么都没发生时，
// 视线必须被引到「哪儿没填」，否则会以为按钮坏了。
const xsPanelRef = ref<HTMLElement | null>(null)
const xsEmailRef = ref<{ focus: () => void } | null>(null)
const provider = reactive({ name: '', protocol: 'openai', base_url: '', api_key: '' })
const selectedModels = ref<string[]>([])
const availableModels = ref<string[]>([])
const modelSearch = ref('')
const manualModel = ref('')
const probeVideo = ref(true)
const discovering = ref(false)
const importing = ref(false)
const discoverMessage = ref('')
const providerDialog = ref(false)
const providerLoading = ref(false)
const providers = ref<any[]>([])
const testingProvider = ref<number | null>(null)
const discoveringProvider = ref<number | null>(null)
const discoveredProviderModels = ref<{ providerId: number; models: string[] } | null>(null)
const editingProvider = ref<any | null>(null)
const providerForm = reactive({ name: '', protocol: 'openai', base_url: '', api_key: '' })

const presets = [
  { key: 'xingsuan', label: '星算AI（推荐）', protocol: 'openai', base_url: 'https://api.xsai5.xyz/v1' },
  { key: 'openai', label: 'OpenAI', protocol: 'openai', base_url: 'https://api.openai.com/v1' },
  { key: 'deepseek', label: 'DeepSeek', protocol: 'openai', base_url: 'https://api.deepseek.com/v1' },
  { key: 'kimi', label: 'Kimi（Moonshot）', protocol: 'openai', base_url: 'https://api.moonshot.cn/v1' },
  { key: 'qwen', label: '通义千问（兼容模式）', protocol: 'openai', base_url: 'https://dashscope.aliyuncs.com/compatible-mode/v1' },
  { key: 'glm', label: '智谱 GLM', protocol: 'openai', base_url: 'https://open.bigmodel.cn/api/paas/v4' },
  { key: 'openrouter', label: 'OpenRouter', protocol: 'openai', base_url: 'https://openrouter.ai/api/v1' },
  { key: 'anthropic', label: 'Anthropic', protocol: 'anthropic', base_url: 'https://api.anthropic.com' },
  { key: 'gemini', label: 'Gemini', protocol: 'gemini', base_url: 'https://generativelanguage.googleapis.com' },
  { key: 'custom', label: '自定义', protocol: 'openai', base_url: '' },
]

const draft = reactive<Record<string, { primary_model_id: number | null; fallback_model_id: number | null }>>({
  text_analysis: { primary_model_id: null, fallback_model_id: null },
  cover_classify: { primary_model_id: null, fallback_model_id: null },
  video_understanding: { primary_model_id: null, fallback_model_id: null },
})

// 「留空」是用户在表单上做的显式选择。数据库里留空只表现为「没有主模型」，
// 和「还没配」长得一样；所以这个选择必须在前端单独记一份，否则用户点了「留空」，
// 重载后表单又会跳回「指定模型」。
const emptyChoice = reactive<Record<string, boolean>>({})

// 每个槽位都必须有中文名：后端 WORK_TYPES 里还有一个可选的「初筛」，漏写它
// 会让工作分配页第四张卡的主标题直接显示英文 work_type。
const workNames: Record<string, string> = {
  text_analysis: '文字分析',
  cover_classify: '封面判类',
  video_understanding: '视频理解',
  prefilter: '初筛（省钱漏斗）',
  embedding: '语义检索（向量）',
  reranking: '搜索结果重排',
}

// 「加工类」与「检索类」是两类不同的工作，混在一张网格里会误导用户。
// 加工类：素材进来后按顺序跑，产出写回素材字段，不配就少一些加工结果。
// 检索类：素材不动，只在用户主动搜索时被调用，不配就少一个搜索入口。
const processingAssignments = computed(() => assignments.value.filter((a) => !a.retrieval))
const retrievalAssignments = computed(() => assignments.value.filter((a) => a.retrieval))

function workTitle(type: string) {
  return workNames[type] || type
}

/** 这个槽位**允不允许**留空（留空 = 用户选择这一步不运行）。与执行方无关。 */
function canLeaveEmpty(item: AssignmentOut) {
  return Boolean(item.can_leave_empty)
}

/** 留空之后有没有后果：有后果时说明文字要讲清「哪些步骤会因此不跑」。 */
function emptyHasConsequence(item: AssignmentOut) {
  return canLeaveEmpty(item) && Boolean(item.empty_skips_steps)
}

/** 表单上当前是否处于「留空」——看用户的选择，而不是看草稿里恰好没有模型。 */
function isEmpty(workType: string) {
  return Boolean(emptyChoice[workType])
}

/** 「指定模型 / 留空」切到「留空」：清空两个槽位，保存后这一步就不运行。 */
function leaveEmpty(workType: string) {
  emptyChoice[workType] = true
  draft[workType].primary_model_id = null
  draft[workType].fallback_model_id = null
}

/** 切回「指定模型」：只把选择器放出来，不擅自替用户填一个模型。 */
function useModel(workType: string) {
  emptyChoice[workType] = false
}

function emptyHint(item: AssignmentOut) {
  // 检索槽位没有「留空 = 这一步不运行」的说法（它们不在加工链路上），
  // 说「选择模型」即可，别把「不运行」这种会让人以为加工停摆的词带进去。
  if (item.work_type === 'embedding') return '选择一个向量模型'
  if (item.work_type === 'reranking') return '选择一个重排模型'
  return item.optional ? '留空 = 这一步不运行' : '选择主模型'
}

/** 留空意味着什么：说清「谁会因此不跑」「去哪里改回来」，不留一句空话。 */
function emptyReason(item: AssignmentOut) {
  if (item.work_type === 'prefilter') {
    return '初筛只是省钱手段：留空就跳过，直接让主模型读全文，不会报错。'
  }
  if (item.work_type === 'video_understanding') {
    // 有后果 = 执行方是「平台自己跑」。这时留空依然合法，但用户必须知道
    // 理解步骤会变成「已跳过」，而不是以为平台偷偷帮他跑了。
    if (emptyHasConsequence(item)) {
      return '留空后平台不做视频理解：「视频理解」步骤会显示「已跳过」，不会报错，但也不会有理解结果；依赖它的爆款拆解会一起跳过。想让平台来跑，就指定一个通过视频检测的模型；想交给外部 Agent，去「系统设置 → 视频理解」把执行方切成「外派」。'
    }
    return '当前执行方不是「平台自己跑」，平台不会调用这里配置的模型，所以留空完全没影响。'
  }
  if (item.work_type === 'text_analysis') {
    return '留空后平台不做文字分析：「分析速览」和「爆款拆解」都会显示「已跳过」，不会报错，但也不会产出摘要、标签和拆解报告。素材同步、下载、转录、视频理解照常工作。'
  }
  if (item.work_type === 'cover_classify') {
    if (emptyHasConsequence(item)) {
      return '留空后视频理解不再判类：类型统一记为「其他」并用通用模板，理解本身照常产出，只是少了按类型定制的提示词。想更准就指定一个模型。'
    }
    return '判类已关闭，平台不会调用这里配置的模型，所以留空完全没影响。'
  }
  return ''
}

/** 卡片右上角的徽标：留空是「已留空」，不是红色「未配置」。 */
function assignmentBadge(item: AssignmentOut) {
  if (item.configured) {
    if (item.auto_configured) return { tone: 'acc', text: '已自动配置' }
    if (!item.primary_configured) return { tone: 'warn', text: '仅备用模型' }
    return { tone: 'ok', text: '已手动配置' }
  }
  // 检索槽位没配不是「已留空（不运行）」——它没有步骤可跳过，只是素材库少一个
  // 搜索入口。用「未启用」说清性质，别让用户以为有个加工步骤停摆了。
  if (item.retrieval) return { tone: '', text: '未启用' }
  if (!canLeaveEmpty(item)) return { tone: 'warn', text: '未配置' }
  // 留空是用户的选择，但「这一步会跳过去」比「已留空」更要紧，所以用警告色区分。
  return emptyHasConsequence(item)
    ? { tone: 'warn', text: '已留空（会跳过）' }
    : { tone: '', text: '已留空（不运行）' }
}

function missingWorkText(state: any) {
  const missing = (state?.missing_work_types || []).map(workTitle)
  return missing.length ? missing.join('、') : '所有工作'
}

function setupHint(state: any) {
  if (state.stage === 'no_provider') return '还没有可用的模型供应商。添加后会读取模型清单。'
  if (state.stage === 'provider_disabled') return '已有供应商但全部停用，启用后才能检测和调用模型。'
  if (state.stage === 'no_models') return `已有 ${state.enabled_provider_count} 个启用供应商，但还没有导入模型。`
  if (state.stage === 'no_assignment') return '模型已导入，但工作还没有分配主模型。'
  if (state.stage === 'assignment_incomplete') return `还没有分配：${missingWorkText(state)}。补齐后才能运行这些工作。`
  if (state.stage === 'assignment_invalid') return `以下工作的已分配模型当前不可用：${missingWorkText(state)}。请修复或改用已通过检测的模型。`
  if (state.stage === 'verify_recommended') return `旧版配置可继续运行，但以下工作尚未实测：${(state.unverified_work_types || []).map(workTitle).join('、')}。建议检测一次能力。`
  if (state.stage === 'ready_with_skips') {
    return `${(state.skipped_work_types || []).map(workTitle).join('、')}已留空，相关步骤会被跳过（不会报错，但也不会有结果）。需要结果就回「工作分配」指定模型。`
  }
  return '供应商、模型和工作分配都已就绪。'
}

function setupActionLabel(action: string) {
  // 「接入供应商」「导入模型」这两步的主路径都是页顶的星算账号登录，
  // 所以按钮文案直接指向那一块，而不是再把用户送进「接入模型供应商」弹窗。
  const labels: Record<string, string> = {
    add_provider: '去登录星算',
    enable_provider: '管理供应商',
    import_models: '去登录星算',
    assign_work: '去分配',
    verify: '检测模型',
  }
  return labels[action] || '下一步'
}

async function verifyUnverifiedModels() {
  tab.value = 'models'
  const unverified = new Set(setupState.value?.unverified_work_types || [])
  if (!unverified.size) {
    ElMessage.info('没有需要检测的已分配模型')
    return
  }
  const targets = new Map<number, { model: any; wantsVideo: boolean }>()
  for (const item of assignments.value || []) {
    if (!unverified.has(item.work_type)) continue
    const ids = [item.primary_model_id, item.fallback_model_id].filter(
      (id): id is number => typeof id === 'number',
    )
    for (const id of ids) {
      const model = models.value.find((m) => m.id === id)
      if (!model || model.probe_status === 'testing') continue
      const existing = targets.get(id)
      const wantsVideo = item.work_type === 'video_understanding'
        || Boolean(model.capabilities?.video?.value)
      targets.set(id, { model, wantsVideo: wantsVideo || Boolean(existing?.wantsVideo) })
    }
  }
  if (!targets.size) {
    ElMessage.info('没有找到需要检测的已分配模型')
    return
  }
  let submitted = 0
  try {
    for (const { model, wantsVideo } of targets.values()) {
      await apiCall('probe_api_model_access_models__model_id__probe_post', { model_id: model.id }, {
        body: { text: true, image: true, video: wantsVideo },
        silent: true,
      })
      submitted += 1
    }
    ElMessage.success(`已提交 ${submitted} 个模型的检测任务`)
    await loadAll({ syncDrafts: false })
    startProbePolling()
  } catch (e) {
    if (submitted) {
      await loadAll({ syncDrafts: false, silent: true })
      startProbePolling()
    }
    ElMessage.error(apiErrorMessage(e, '发起模型检测失败'))
  }
}

const { run: runSetupAction, loading: setupActionBusy } = useAction(async (action: string) => {
  if (action === 'enable_provider') {
    await openProviders()
    return
  }
  if (action === 'assign_work') {
    tab.value = 'assignments'
    return
  }
  if (action === 'verify') {
    await verifyUnverifiedModels()
    return
  }
  focusAccountLogin()
})

function workHint(type: string) {
  if (type === 'text_analysis') return '读文字，不需要看画面。分析速览（摘要 + 标签）与爆款拆解都走这里；拆解吃的是转录和视频理解的结论，所以值得分配一个更强的模型。留空则这两个功能都不产出'
  if (type === 'cover_classify') return '读文字，也能看封面图，输出分类结果。留空则视频理解不判类、统一用通用模板，理解本身仍会产出'
  if (type === 'prefilter') return '便宜的模型先读一遍转录，判断这条值不值得往下走；不值得就不花主模型的钱'
  if (type === 'embedding') return '把素材的标题和转录变成向量，让素材库能按意思搜。它不生成任何内容，只决定你搜得到什么'
  if (type === 'reranking') return '向量给出候选后，它再把每条候选读一遍重新打分。比向量准，尤其短查询；不配就直接用向量排序'
  return '真正看视频画面，结合转录输出结构化理解'
}

function workLabels(types: string[]) {
  return (types || []).map(workTitle).join('、') || '—'
}

function capabilityTags(row: any) {
  const caps = row.capabilities || {}
  const out = []
  const add = (key: string, label: string) => {
    const value = caps[key]
    if (!value) return
    const stale = value.source === 'stale'
    // 能力来源决定后缀措辞：措辞本身就是信息，用户据此知道该不该再测一次。
    // catalog = 照抄开源能力表（未实测）；probe = 真的打过上游；
    // manual_override = 人工确认。三者可信度不同，不能都写成一样的绿标。
    const suffix = stale
      ? '（需重新检测）'
      : value.source === 'legacy'
        ? '（待检测）'
        : value.source === 'manual_override'
          ? '（手工）'
          : value.source === 'catalog'
            ? '（能力表）'
            : ''
    out.push({
      key,
      label: `${label}${suffix}${value.value ? '' : '（不支持）'}`,
      className: stale ? 'warn' : value.value ? 'ok' : 'bad',
      // 作废的实测被能力表接管时，说清「之前那次为什么不算数」，否则用户会
      // 以为结论自己在变。
      title: value.replaced_probe
        ? `旧版实测结论已作废（探针本身判错了），当前依据：${value.detail || '能力表'}`
        : value.detail || '',
    })
  }
  add('text', '文字')
  add('image', '看图')
  add('video', '看视频')
  return out
}

function staleMessage(row: any) {
  const caps = row.capabilities || {}
  for (const key of ['text', 'image', 'video']) {
    if (caps[key]?.source === 'stale') return caps[key].detail || '供应商连接配置已变更，需重新检测'
  }
  return ''
}

function protocolSourceLabel(row: any) {
  const source = row.protocol_source || 'inherit'
  if (source === 'manual') return '手动指定'
  if (source === 'auto') return '自动检测'
  return `跟随供应商 ${row.provider_protocol || ''}`.trim()
}

async function setModelProtocol(row: any, value: string) {
  if (modelBusy.value !== null) return
  modelBusy.value = row.id
  try {
    await apiCall('patch_model_api_model_access_models__model_id__patch', { model_id: row.id },
      { body: value === 'inherit' ? { protocol_source: 'inherit' } : { protocol: value }, silent: true })
    await loadAll({ syncDrafts: false })
  } catch (e) {
    ElMessage.error(apiErrorMessage(e, '保存协议设置失败'))
  } finally {
    modelBusy.value = null
  }
}

function canManuallyMarkVideo(row: any) {
  const video = row.capabilities?.video
  if (!row.capabilities || Object.keys(row.capabilities).length === 0) return false
  if (video?.source === 'stale') return false
  if (video?.value === true) return false
  return video?.source === 'probe' || video === undefined || video === null
}

function probeLabel(status: string) {
  // catalogued / not_applicable 是「能力表优先」带来的两个新状态：都不是失败，
  // 所以措辞要落在中性档，不能让用户误以为要处理什么东西。
  return ({
    untested: '未检测',
    testing: '检测中',
    passed: '已通过',
    partial: '部分通过',
    failed: '检测失败',
    skipped: '已跳过',
    catalogued: '已对照能力表',
    not_applicable: '非对话模型',
  } as any)[status] || status
}

function probeClass(status: string) {
  if (status === 'passed' || status === 'catalogued') return 'ok'
  if (status === 'failed') return 'bad'
  // not_applicable 是「这个模型本来就不干这活」，不是错误，用中性徽标。
  if (status === 'not_applicable') return ''
  return 'warn'
}

function fmt(value: string | null) {
  return formatDateTime(value)
}

async function loadAll(options: { syncDrafts?: boolean; silent?: boolean } = {}) {
  if (!options.silent) loading.value = true
  try {
    const [m, a, legacy] = await Promise.all([
      apiCall('list_models_api_model_access_models_get', {}, { silent: true }),
      apiCall('list_assignments_api_model_access_assignments_get', {}, { silent: true }),
      apiCall('legacy_migration_overview_api_model_access_legacy_get', {}, { silent: true }),
    ])
    models.value = m
    assignments.value = a.assignments
    setupState.value = a.setup_state || null
    legacyStatus.value = legacy.detected || legacy.claimed ? legacy : null
    if (options.syncDrafts !== false) {
      for (const item of assignments.value) {
        draft[item.work_type] = {
          primary_model_id: item.primary_model_id,
          fallback_model_id: item.fallback_model_id,
        }
        // 「留空」是用户的选择，现在由后端记着（``left_empty``），不再靠前端猜。
        // 只看「有没有主模型」是不行的：那会把「还没配」也画成「已留空」，
        // 用户重载页面后会发现自己的选择被系统替他做了。
        emptyChoice[item.work_type] = Boolean(item.left_empty)
      }
    }
  } catch (e) {
    if (!options.silent) ElMessage.error(apiErrorMessage(e, '加载模型接入失败'))
  } finally {
    if (!options.silent) loading.value = false
  }
}

function candidates(workType: string) {
  const required = assignments.value.find((item) => item.work_type === workType)?.required_capabilities
    || (workType === 'video_understanding' ? ['json', 'video'] : ['text', 'json'])
  return models.value.filter((m) => {
    if (!m.enabled || m.provider_enabled === false) return false
    const caps = m.capabilities || {}
    return required.every((key: string) => !!(caps[key]?.value))
  })
}

function modelLabel(model: any) {
  return model.display_name || model.model_key
}

/**
 * 卡片里「当前生效」的两个模型（主 / 备）。
 *
 * 读的是**已保存**的 `item.primary_model`，不是上面那两个下拉的编辑态：
 * 这一块回答的是「这一步现在实际会调谁」，如果跟着未保存的选择变，就会在用户
 * 还没点保存时先撒谎。
 */
function savedModels(item: AssignmentOut) {
  const out: { id: number; model_key: string; name: string; role: 'primary' | 'fallback' }[] = []
  if (item.primary_model) {
    out.push({
      id: item.primary_model.id,
      model_key: item.primary_model.model_key,
      name: modelLabel(item.primary_model),
      role: 'primary',
    })
  }
  if (item.fallback_model) {
    out.push({
      id: item.fallback_model.id,
      model_key: item.fallback_model.model_key,
      name: modelLabel(item.fallback_model),
      role: 'fallback',
    })
  }
  return out
}

function toggleExpand(id: number) {
  if (expanded.has(id)) expanded.delete(id)
  else expanded.add(id)
}

async function toggleCall(id: number) {
  if (expandedCalls.has(id)) expandedCalls.delete(id)
  else {
    expandedCalls.add(id)
    const row = calls.value.find((item) => item.id === id)
    if (row) await loadCallGroup(row.attempt_group_id)
  }
}

function switchCalls() {
  tab.value = 'calls'
  if (!callsLoading.value) reloadCalls()
}

function refreshCurrent() {
  if (tab.value === 'calls') return loadCalls()
  return loadAll()
}

function reloadCalls() {
  callOffset.value = 0
  return loadCalls()
}

function changeCallPage(nextPage: number) {
  callOffset.value = Math.max(0, (nextPage - 1) * callLimit)
  return loadCalls()
}

async function loadCalls() {
  callsLoading.value = true
  try {
    const params: Record<string, string | number> = { limit: callLimit, offset: callOffset.value }
    if (callFilters.work_type) params.work_type = callFilters.work_type
    if (callFilters.status) params.status = callFilters.status
    if (callFilters.model_id) params.model_id = callFilters.model_id
    const assetId = callFilters.asset_id.trim()
    if (assetId && !/^\d+$/.test(assetId)) {
      ElMessage.warning('素材 ID 请填数字')
      return
    }
    if (assetId) params.asset_id = Number(assetId)
    const { data, total: count } = await apiCallWithMeta('list_calls_api_model_access_calls_get', params, {
      silent: true,
    })
    calls.value = data
    callTotal.value = count
    for (const key of Object.keys(callGroups)) delete callGroups[key]
  } catch (e) {
    ElMessage.error(apiErrorMessage(e, '加载调用记录失败'))
  } finally {
    callsLoading.value = false
  }
}

async function loadCallGroup(groupId: string) {
  if (!groupId || callGroups[groupId] || callGroupLoading.has(groupId)) return
  callGroupLoading.add(groupId)
  try {
    const data = await apiCall('get_call_group_api_model_access_calls__attempt_group_id__get', {
      attempt_group_id: groupId,
    }, { silent: true })
    callGroups[groupId] = data
  } catch (e) {
    ElMessage.error(apiErrorMessage(e, '加载同组调用失败'))
  } finally {
    callGroupLoading.delete(groupId)
  }
}

function groupCalls(row: any) {
  const rows = callGroups[row.attempt_group_id] || []
  return rows.length > 1 ? rows : []
}

function callWorkLabel(row: any) {
  return workTitle(row.work_type || '')
}

function callStatusLabel(status: string) {
  return ({ running: '调用中', ok: '成功', error: '失败' } as any)[status] || status
}

function callClass(status: string) {
  if (status === 'ok') return 'ok'
  if (status === 'error') return 'bad'
  return 'warn'
}

function fmtDuration(value: number) {
  if (!value) return '—'
  if (value < 1000) return `${value} ms`
  return `${(value / 1000).toFixed(value < 10000 ? 1 : 0)} s`
}

/** 归一化后的 token 用量（总计 / 输入 / 输出 + 缓存与推理提示）。 */
function callUsage(row: any) {
  return normalizeUsage(row?.usage)
}

/** 有没有原始 usage 报文可看：空对象不算，免得折叠块点开是一片空白。 */
function hasRawUsage(row: any) {
  const u = row?.usage
  return Boolean(u && typeof u === 'object' && Object.keys(u).length)
}

function rawUsageText(row: any) {
  return JSON.stringify(row?.usage ?? {}, null, 2)
}

function rawUsageLength(row: any) {
  return rawUsageText(row).length
}

async function openProviders() {
  providerDialog.value = true
  editingProvider.value = null
  await loadProviders()
}

async function loadProviders(silent = false) {
  if (!silent) providerLoading.value = true
  try {
    const data = await apiCall('list_providers_api_model_access_providers_get', {}, { silent: true })
    providers.value = data
  } catch (e) {
    if (!silent) ElMessage.error(apiErrorMessage(e, '加载供应商失败'))
  } finally {
    if (!silent) providerLoading.value = false
  }
}

// 页顶那块「账号 + 余额 + 充值」只对星算供应商有意义：充值页是星算的，
// 换别的网关点过去是错的。手动粘贴密钥建的星算供应商也算，因为余额同样查得到。
const xingsuanProvider = computed<any | null>(
  () => (providers.value || []).find((p: any) => p.preset_key === 'xingsuan') || null,
)

function openAccountForm() {
  xsFormOpen.value = true
  xsLoginMessage.value = ''
  xsLoginFailed.value = false
  window.setTimeout(() => xsEmailRef.value?.focus(), 60)
}

function editProvider(row: any) {
  editingProvider.value = row
  Object.assign(providerForm, {
    name: row.name,
    protocol: row.protocol,
    base_url: row.base_url,
    api_key: '',
  })
}

const { run: saveProvider, loading: savingProvider } = useAction(async () => {
  if (!editingProvider.value) return
  const payload: Record<string, string> = {
    name: providerForm.name,
    protocol: providerForm.protocol,
    base_url: providerForm.base_url,
  }
  if (providerForm.api_key) payload.api_key = providerForm.api_key
  try {
    await apiCall('patch_provider_api_model_access_providers__provider_id__patch', {
      provider_id: editingProvider.value.id,
    }, { body: payload, silent: true })
    editingProvider.value = null
    await loadProviders(true)
    await loadAll({ syncDrafts: false })
  } catch (e) {
    ElMessage.error(apiErrorMessage(e, '保存供应商失败'))
  }
})

const { run: toggleProvider } = useAction(async (row: any) => {
  if (providerActionBusy.value !== null) return
  providerActionBusy.value = row.id
  try {
    await apiCall('patch_provider_api_model_access_providers__provider_id__patch', {
      provider_id: row.id,
    }, { body: { enabled: !row.enabled }, silent: true })
    await loadProviders(true)
    await loadAll({ syncDrafts: false })
  } catch (e) {
    ElMessage.error(apiErrorMessage(e, '切换供应商失败'))
  } finally {
    providerActionBusy.value = null
  }
})

const { run: removeProvider } = useAction(async (row: any) => {
  if (!window.confirm(`删除供应商「${row.name}」？该供应商下还有模型时无法删除，请先删除模型。`)) return
  if (providerActionBusy.value !== null) return
  providerActionBusy.value = row.id
  try {
    await apiCall('delete_provider_api_model_access_providers__provider_id__delete', {
      provider_id: row.id,
    }, { silent: true })
    await loadProviders(true)
    await loadAll({ syncDrafts: false })
  } catch (e) {
    ElMessage.error(apiErrorMessage(e, '删除供应商失败'))
  } finally {
    providerActionBusy.value = null
  }
})

function openAdd() {
  addDialog.value = true
  providerPreset.value = 'xingsuan'
  Object.assign(provider, { name: '星算AI', protocol: 'openai', base_url: 'https://api.xsai5.xyz/v1', api_key: '' })
  selectedModels.value = []
  availableModels.value = []
  modelSearch.value = ''
  manualModel.value = ''
  discoverMessage.value = ''
}

/** 关掉可能开着的弹窗，把视线和焦点送回页顶的主入口。 */
function focusAccountLogin() {
  addDialog.value = false
  xsLoginMessage.value = ''
  xsLoginFailed.value = false
  tab.value = 'models'
  // 点击任何「去登录」都必须真的露出表单：已接入时表单默认是收起的，
  // 只滚动不展开，用户滚到页顶看到的还是余额块，会以为按钮没反应。
  xsFormOpen.value = true
  xsPanelRef.value?.scrollIntoView({ block: 'center' })
  window.setTimeout(() => xsEmailRef.value?.focus(), 60)
}

/** 弹窗里点「去上面用账号登录」：与空状态按钮同一条路径。 */
function backToAccountLogin() {
  focusAccountLogin()
}

function applyPreset(key: string) {
  const preset = presets.find((p) => p.key === key)
  if (!preset) return
  provider.protocol = preset.protocol
  provider.base_url = preset.base_url
  provider.name = preset.key === 'xingsuan' ? '星算AI' : preset.label
}

/**
 * 账号登录：这次请求同步完成「换密钥 + 导入全部模型 + 排队探测」，所以成功后
 * 不需要用户再勾任何模型。分配要等探测结果，交给轮询去做。
 */
const { run: loginXingsuan, loading: xsLoggingIn } = useAction(async () => {
  if (!xsAccount.email.trim() || !xsAccount.password) {
    xsLoginFailed.value = true
    xsLoginMessage.value = '请填写星算邮箱和密码'
    xsEmailRef.value?.focus()
    return
  }
  xsLoginFailed.value = false
  xsLoginMessage.value = xsCaptcha.value ? '正在用验证码登录…' : '正在登录星算…'
  try {
    const data = await apiCall('xingsuan_login_api_model_access_xingsuan_login_post', {}, {
      body: {
        email: xsAccount.email.trim(),
        password: xsAccount.password,
        captcha_id: xsCaptcha.value?.id || '',
        captcha_code: xsAccount.captcha_code.trim(),
      },
      silent: true,
    })
    xsLoginFailed.value = data.status !== 'ok'
    xsLoginMessage.value = data.message || ''
    if (data.status === 'need_captcha') {
      // 新验证码换掉旧的：星算的验证码是一次性的，重试必须用新的那张。
      xsCaptcha.value = data.captcha || null
      xsAccount.captcha_code = ''
      return
    }
    if (data.status === 'invalid_credentials') {
      if (data.captcha) {
        xsCaptcha.value = data.captcha
        xsAccount.captcha_code = ''
      }
      return
    }
    if (data.status !== 'ok') {
      if (data.captcha) xsCaptcha.value = data.captcha
      return
    }

    // 成功：密码已经没用了，立刻从内存清掉，不留到下一次打开对话框。
    Object.assign(xsAccount, { password: '', captcha_code: '' })
    xsCaptcha.value = null
    let message = `已接入 ${data.model_count} 个模型，正在后台检测能力`
    if (data.kept_in_use?.length) message += `；${data.kept_in_use.length} 个旧模型仍在分配中，已改为停用`
    ElMessage.success(message)
    addDialog.value = false
    await loadAll()
    // 登录顺带把余额写进了库：立刻重拉供应商，让页顶那块马上显示真实余额和充值入口，
    // 而不是等用户自己去点一次刷新。
    await loadProviders()
    xsFormOpen.value = false
    startProbePolling()
    await assignDiagnose()
  } catch (e) {
    xsLoginFailed.value = true
    xsLoginMessage.value = apiErrorMessage(e, '登录请求失败，请检查网络后重试')
  }
})

// 三个核心槽位里还有空的（或缺主模型）才值得发一次自动分配请求。
// 只有「必须配、且确实空着」的槽位才值得发一次自动分配请求。留空即不运行的槽位
// （执行方为外派/关闭时的视频理解、初筛）不算空槽——替用户补一个模型等于替他做了
// 一个他明确没做的选择，还会在每次打开页面时记一条审计。
// 检索槽位同样不算：自动分配只该补加工链路，悄悄给 9k 条素材开始建索引是最贵的
// 那种「帮用户做主」。
const missingAssignment = computed(() =>
  (assignments.value || []).some(
    (row: any) => !row.retrieval && !row.primary_model_id && !row.optional,
  ),
)

/** 探测跑完（或用户中途回来）时补齐空槽位；后端可重放，所以轮询和收尾都调它。 */
async function assignDiagnose() {
  try {
    const data = await apiCall('xingsuan_assign_api_model_access_xingsuan_assign_post', {}, { silent: true })
    if (data.probing) return
    if (data.filled_work_types?.length) {
      ElMessage.success(`已自动分配：${data.filled_work_types.map(workTitle).join('、')}`)
      await loadAll()
    }
  } catch { /* axios 已提示 */ }
}

const filteredModels = computed(() => {
  const keyword = modelSearch.value.trim().toLowerCase()
  if (!keyword) return availableModels.value
  return availableModels.value.filter((name) => name.toLowerCase().includes(keyword))
})

function selectAllModels() {
  selectedModels.value = [...filteredModels.value]
}

function addManualModel() {
  const name = manualModel.value.trim()
  if (!name) return
  if (!availableModels.value.includes(name)) availableModels.value = [...availableModels.value, name]
  if (!selectedModels.value.includes(name)) selectedModels.value = [...selectedModels.value, name]
  manualModel.value = ''
}

async function discover() {
  if (!provider.api_key.trim()) {
    discoverMessage.value = '请先填写 API Key'
    return
  }
  discovering.value = true
  discoverMessage.value = '正在读取模型清单…'
  try {
    const data = await apiCall('preview_models_api_model_access_providers_preview_models_post', {}, {
      body: {
        protocol: provider.protocol,
        base_url: provider.base_url,
        api_key: provider.api_key,
        name: provider.name,
        preset_key: providerPreset.value,
      },
      silent: true,
    })
    availableModels.value = data.models || []
    selectedModels.value = selectedModels.value.filter((name) => availableModels.value.includes(name))
    discoverMessage.value = `找到 ${availableModels.value.length} 个模型`
  } catch (e) {
    discoverMessage.value = apiErrorMessage(e, '清单读取失败，可以在下面手动输入模型名')
  } finally {
    discovering.value = false
  }
}

async function submitImport() {
  importing.value = true
  try {
    const data = await apiCall('provider_import_models_api_model_access_providers_import_models_post', {}, {
      body: {
        name: provider.name,
        preset_key: providerPreset.value,
        protocol: provider.protocol,
        base_url: provider.base_url,
        api_key: provider.api_key,
        models: selectedModels.value.map((model_key) => ({ model_key, display_name: model_key })),
        probe: { text: true, image: true, video: probeVideo.value },
      },
      silent: true,
    })
    const removed = data.removed?.length || 0
    const kept = data.kept_in_use?.length || 0
    let message = `已导入 ${selectedModels.value.length} 个模型`
    if (removed) message += `，下线删除 ${removed} 个`
    if (kept) message += `，${kept} 个仍在工作分配中已改为停用`
    ElMessage.success(message)
    addDialog.value = false
    await loadAll()
    startProbePolling()
  } catch (e) {
    ElMessage.error(apiErrorMessage(e, '导入模型失败'))
  } finally {
    importing.value = false
  }
}

/** 余额刷新中：让用户知道点下去有反应（外部请求最长 15s，没有反馈会以为没点到）。 */
const refreshingBalance = ref(0)

function balanceTitle(p: any) {
  if (p.balance_error) {
    return p.balance_amount == null
      ? `没取到余额：${p.balance_error}（点击重试）`
      : `刷新失败：${p.balance_error}\n显示的是${fmtBalanceTime(p)}的结果（点击重试）`
  }
  if (p.balance_amount == null) return '点击查询余额（手动，不自动轮询）'
  return `${fmtBalanceTime(p)}刷新（点击重新查询）`
}

function fmtBalanceTime(p: any) {
  if (!p.balance_updated_at) return ''
  const d = new Date(p.balance_updated_at.endsWith('Z') ? p.balance_updated_at : `${p.balance_updated_at}Z`)
  if (Number.isNaN(d.getTime())) return ''
  const pad = (n: number) => String(n).padStart(2, '0')
  // 同年只显示「月-日 时:分」，跨年才带年份，避免每次都占满一行。
  const stamp = `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`
  return d.getFullYear() === new Date().getFullYear() ? `${stamp} ` : `${d.getFullYear()}-${stamp} `
}

async function refreshBalance(row: any) {
  if (refreshingBalance.value) return
  refreshingBalance.value = row.id
  try {
    await apiCall('refresh_balance_api_model_access_providers__provider_id__refresh_balance_post', {
      provider_id: row.id,
    }, { silent: true })
    await loadProviders(true)
  } catch (e) {
    ElMessage.error(apiErrorMessage(e, '刷新余额失败'))
  } finally {
    refreshingBalance.value = 0
  }
}

async function refreshLatency(row: any) {
  if (refreshingLatency.value) return
  refreshingLatency.value = row.id
  try {
    await apiCall('refresh_latency_api_model_access_providers__provider_id__refresh_latency_post', {
      provider_id: row.id,
    }, { silent: true })
    await loadProviders(true)
  } catch (e) {
    ElMessage.error(apiErrorMessage(e, '测试延迟失败'))
  } finally {
    refreshingLatency.value = null
  }
}

async function testProvider(row: any) {
  if (testingProvider.value) return
  testingProvider.value = row.id
  try {
    const data = await apiCall('test_provider_api_model_access_providers__provider_id__test_post', {
      provider_id: row.id,
    }, { silent: true })
    ElMessage({ message: data.message || (data.ok ? '连接成功' : '连接失败'), type: data.ok ? 'success' : 'warning' })
    await loadProviders(true)
  } catch (e) {
    ElMessage.error(apiErrorMessage(e, '测试连接失败'))
  } finally {
    testingProvider.value = null
  }
}

async function discoverProviderModels(row: any) {
  if (discoveringProvider.value) return
  discoveringProvider.value = row.id
  discoveredProviderModels.value = null
  try {
    const data = await apiCall('discover_models_api_model_access_providers__provider_id__discover_models_post', {
      provider_id: row.id,
    }, { silent: true })
    const names = data.models || []
    discoveredProviderModels.value = { providerId: row.id, models: names }
    ElMessage.success(`读取到 ${names.length} 个模型`)
  } catch (e) {
    ElMessage.error(apiErrorMessage(e, '读取模型清单失败'))
  } finally {
    discoveringProvider.value = null
  }
}

function fmtBalance(row: any) {
  if (row.balance_amount === null || row.balance_amount === undefined) return '—'
  return `¥${Number(row.balance_amount).toFixed(2)}`
}

function fmtLatency(row: any) {
  if (row.latency_ms === null || row.latency_ms === undefined) return '—'
  return `${row.latency_ms}ms`
}

// 当前结论的来源，用在实测确认框里，让用户知道「再测一次」是覆盖什么。
function modelCatalogEntry(row: any) {
  const caps = row.capabilities || {}
  const text = caps.text || {}
  // 内置表是 models.dev 的离线快照，命中内置表时不要谎称「来自 models.dev 远端」。
  // detail 由后端 model_catalog.describe() 生成，以来源名开头（「内置能力表：」/「models.dev：」）。
  if (text.source === 'catalog') {
    if (text.replaced_probe) return '能力表（旧实测已作废）'
    return String(text.detail || '').startsWith('内置能力表')
      ? '内置能力表（models.dev 快照）'
      : '开源能力表（models.dev）'
  }
  if (text.source === 'probe') return '上次实测'
  if (text.source === 'manual_override') return '人工标记'
  return '未知来源'
}

const { run: probe, loading: probeBusy } = useAction(async (row: any) => {
  let wantsVideo = false
  try {
    const entry = modelCatalogEntry(row)
    await ElMessageBox.confirm(
      `会真的调用一次上游确认这个模型能否干活，产生极少量费用。当前能力来自${entry}。`
      + '文字与看图必测；含视频会多一次视频调用。',
      '真机实测这个模型',
      {
        confirmButtonText: '包含视频',
        cancelButtonText: '不含视频',
        type: 'warning',
        distinguishCancelAndClose: true,
      },
    )
    wantsVideo = true
  } catch (action) {
    if (action === 'close') return
  }
  probingRowId.value = row.id
  try {
    await apiCall('probe_api_model_access_models__model_id__probe_post', { model_id: row.id },
      { body: { text: true, image: true, video: wantsVideo }, silent: true })
    await loadAll({ syncDrafts: false })
    startProbePolling()
  } catch (e) {
    ElMessage.error(apiErrorMessage(e, '发起模型检测失败'))
  } finally {
    probingRowId.value = null
  }
})

const { run: markVideoCapability } = useAction(async (row: any) => {
  let value = ''
  try {
    const result = await ElMessageBox.prompt(
      '只有在你已确认该模型能读取视频画面时再标记。请填写依据，运行失败仍会照常记录。',
      '手工标记视频能力',
      {
        confirmButtonText: '确认标记',
        cancelButtonText: '取消',
        inputPlaceholder: '例如：自有网关已实测支持视频',
        inputValidator: (text: string) => Boolean(text?.trim()) || '请填写标记依据',
      },
    )
    value = result.value
  } catch (action) {
    if (action === 'cancel' || action === 'close') return
    ElMessage.error(apiErrorMessage(action, '打开标记对话框失败'))
    return
  }
  if (modelBusy.value !== null) return
  modelBusy.value = row.id
  try {
    await apiCall('manual_capability_api_model_access_models__model_id__manual_capability_post', { model_id: row.id }, {
      body: { video: true, reason: value.trim() },
      silent: true,
    })
    await loadAll({ syncDrafts: false })
  } catch (e) {
    ElMessage.error(apiErrorMessage(e, '标记视频能力失败'))
  } finally {
    modelBusy.value = null
  }
})

// 3s * 140 ≈ 7 minutes.  After that the UI must stop pretending work is still
// running: refresh once, surface the server state, and re-enable the buttons.
const PROBE_POLL_LIMIT = 140
let probeAttempt = 0
const probePolling = usePolling(async ({ signal }) => {
  probeAttempt += 1
  if (probeAttempt >= PROBE_POLL_LIMIT) {
    probePolling.stop()
    await finishProbeTimeout()
    return
  }
  let data: ModelOut[]
  try {
    data = await apiCall('list_models_api_model_access_models_get', {}, { signal, silent: true })
    models.value = data
  } catch (e) {
    if ((e as { canceled?: boolean })?.canceled) return
    if (probeAttempt + 1 >= PROBE_POLL_LIMIT) {
      probePolling.stop()
      await finishProbeTimeout()
    }
    return
  }
  if (models.value.some((m) => m.probe_status === 'testing')) return
  // 探测全部结束：后端 worker 已经在探测后分配过，这里再调一次是为了覆盖
  // 「探测结束时用户正看着页面但 worker 那条分配失败」的情况，接口可重放。
  probePolling.stop()
  void assignDiagnose()
}, {
  interval: 3000,
  silent: true,
  immediate: false,
  autoStart: false,
  backoff: 1,
  maxInterval: 3000,
  onError: () => {},
})

function startProbePolling() {
  probeAttempt = 0
  probePolling.stop()
  void probePolling.trigger()
}

async function finishProbeTimeout() {
  try {
    // Ask the server to reconcile stale probes instead of leaving rows stuck
    // in "testing" forever.  Healthy running jobs are not touched.
    const data = await apiCall('reconcile_probes_api_model_access_probes_reconcile_post', {}, {
      body: { older_than_minutes: 7 },
      silent: true,
    })
    models.value = data.models || []
    ElMessage({
      type: data.recovered ? 'warning' : 'info',
      duration: 8000,
      message: data.recovered
        ? `模型检测超时，已恢复 ${data.recovered} 个卡住的检测状态；现在可以重新检测`
        : '模型检测轮询已超时，已刷新最新状态',
    })
  } catch {
    // Falling back to a read keeps the user informed even if reconciliation
    // itself fails; the buttons are enabled because no poll is running.
    try {
      const data = await apiCall('list_models_api_model_access_models_get', {}, { silent: true })
      models.value = data
    } catch { /* 上面已给出超时提示 */ }
    ElMessage({ type: 'warning', duration: 8000, message: '模型检测轮询已超时，未能确认最终状态；可重新检测' })
  }
}

const { run: toggleEnabled } = useAction(async (row: any) => {
  if (modelBusy.value !== null) return
  modelBusy.value = row.id
  try {
    await apiCall('patch_model_api_model_access_models__model_id__patch', { model_id: row.id }, {
      body: { enabled: !row.enabled },
      silent: true,
    })
    await loadAll({ syncDrafts: false })
  } catch (e) {
    ElMessage.error(apiErrorMessage(e, '操作失败'))
  } finally {
    modelBusy.value = null
  }
})

const { run: removeModel } = useAction(async (row: any) => {
  if (!window.confirm(`删除模型「${row.display_name || row.model_key}」？`)) return
  if (modelBusy.value !== null) return
  modelBusy.value = row.id
  try {
    await apiCall('delete_model_api_model_access_models__model_id__delete', { model_id: row.id }, {
      silent: true,
    })
    await loadAll({ syncDrafts: false })
  } catch (e) {
    ElMessage.error(apiErrorMessage(e, '删除模型失败'))
  } finally {
    modelBusy.value = null
  }
})

const { run: saveAssignment, loading: assignmentSaving } = useAction(async (workType: string) => {
  if (!isEmpty(workType)) {
    const current = draft[workType]
    if (!current?.primary_model_id && !current?.fallback_model_id) {
      ElMessage.warning('请先选择主模型，或切换为留空')
      return
    }
  }
  savingWork.value = workType
  try {
    await apiCall('update_assignment_api_model_access_assignments__work_type__put', { work_type: workType }, {
      body: { ...draft[workType], left_empty: isEmpty(workType) },
      silent: true,
    })
    ElMessage.success(isEmpty(workType) ? '已留空：这一步不会运行' : '已保存模型分配')
    await loadAll()
  } catch (e) {
    ElMessage.error(apiErrorMessage(e, '保存模型分配失败'))
  } finally {
    savingWork.value = null
  }
})

const { run: recommend, loading: recommendBusy } = useAction(async () => {
  try {
    await apiCall('recommend_assignments_api_model_access_assignments_recommend_post', {}, { silent: true })
    await loadAll({ syncDrafts: false })
  } catch (e) {
    ElMessage.error(apiErrorMessage(e, '恢复自动推荐失败'))
  }
})

onMounted(async () => {
  await loadAll()
  // 页顶的余额/充值块要用供应商数据。这里只读一次，失败也不拦页面：
  // 拉不到供应商不该让整页打不开，用户还能照常登录接入。
  void loadProviders().then(() => {
    // 已经接入过的人默认收起登录表单：他要看的是余额和充值。
    if (xingsuanProvider.value) xsFormOpen.value = false
  })
  if (models.value.some((m) => m.probe_status === 'testing')) startProbePolling()
  // 用户可能刚登录完就关页面再回来：空槽位在这里补，不依赖那次标签页还开着。
  // 只在确实缺分配时才发这个写请求，否则每次打开页面都会记一条审计。
  else if (missingAssignment.value) void assignDiagnose()
})
</script>

<style scoped>
/* 星算账号登录：页顶的一级入口。
   它是这一页的主路径（登录即接入），所以用整块版面 + 真正能提交的表单，
   而不是一条提示条加一个通往弹窗的按钮。 */
.xs-connect {
  display: grid;
  gap: 12px;
  padding: 16px 18px 14px;
  border: 2px solid var(--ink);
  background: color-mix(in oklab, var(--accent-soft) 46%, var(--surface));
  box-shadow: var(--shadow-1);
}
.xs-connect-head {
  display: grid;
  grid-template-columns: auto minmax(0, 1fr) auto;
  align-items: start;
  gap: 14px 16px;
}
/* 星算官方标志：它自带深蓝方形底，所以不再套一层强调色方块，只留一条硬边把
   它和页面米白纸面隔开。尺寸跟原来那个 32px 图块对齐，版面节奏不变。 */
.xs-mark {
  width: 40px;
  height: 40px;
  display: block;
  border: 1px solid var(--ink);
  object-fit: contain;
}
.xs-connect-copy { min-width: 0; }
.xs-connect-copy h2 {
  margin: 0;
  font-size: var(--fs-lg);
  color: var(--ink);
  letter-spacing: -0.01em;
}
.xs-connect-copy p {
  margin: 5px 0 0;
  max-width: 78ch;
  color: var(--ink-2);
  font-size: var(--fs-sm);
  line-height: 1.6;
}
.xs-home {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  color: var(--accent);
  font-size: var(--fs-sm);
  text-decoration: none;
  white-space: nowrap;
  padding-top: 4px;
}
.xs-home:hover { text-decoration: underline; text-underline-offset: 3px; }
.xs-head-actions {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
  justify-content: flex-end;
}
.xs-head-actions .ui-btn { text-decoration: none; }
/* 已接入账号条：一行里说清「是谁、还有多少钱、去哪充值」。
   余额用等宽字体单独成块，因为它是这块版面里唯一需要被快速读到的数字。 */
.xs-account {
  display: flex;
  align-items: center;
  gap: 14px;
  flex-wrap: wrap;
  padding: 10px 14px;
  border: 1px solid var(--line);
  background: var(--surface);
}
.xs-account-flag {
  padding: 1px 6px;
  border: 1px solid var(--ok);
  background: var(--ok-soft);
  color: var(--ink);
  font-size: var(--fs-xs);
  line-height: 1.6;
  white-space: nowrap;
}
.xs-account-name {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  max-width: 34ch;
  color: var(--ink);
  font-size: var(--fs-sm);
}
.xs-account-money { display: flex; align-items: baseline; gap: 6px; }
.xs-account-money .label { color: var(--muted); font-size: var(--fs-xs); }
.xs-account-money .value {
  font-family: var(--font-mono);
  font-size: var(--fs-lg);
  font-weight: 600;
  color: var(--ink);
  letter-spacing: -0.01em;
}
.xs-account-money .value.stale { opacity: 0.72; }
.xs-account-time { color: var(--muted); font-size: var(--fs-xs); }
.xs-account-actions { display: flex; align-items: center; gap: 8px; margin-left: auto; }
.xs-account-actions .ui-btn { text-decoration: none; }
.xs-account-note {
  margin: 0;
  color: var(--muted);
  font-size: var(--fs-xs);
  line-height: 1.6;
}
.xs-connect-form {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 1fr) auto;
  align-items: end;
  gap: 10px 14px;
  padding: 12px 14px;
  border: 1px solid var(--line);
  background: var(--surface);
}
.xs-field { min-width: 0; }
.xs-field label { display: block; margin-bottom: 4px; color: var(--ink-2); font-size: var(--fs-sm); }
.xs-submit { height: 32px; white-space: nowrap; }
/* 验证码出现时单独占一整行：它不是一个「字段」，而是登录被拦下后的第二步，
   压在密码右边会让人以为还要填第四个值才能提交。 */
.xs-captcha-field { grid-column: 1 / -1; }
.xs-captcha-row { display: grid; grid-template-columns: auto minmax(0, 260px); gap: 12px; align-items: center; }
.xs-captcha-row img {
  height: 38px;
  border: 1px solid var(--line);
  background: var(--surface-2);
  display: block;
}
.xs-connect-msg {
  margin: 0;
  padding: 8px 12px;
  border: 1px solid color-mix(in oklab, var(--ok) 42%, var(--line));
  background: var(--ok-soft);
  color: var(--ink);
  font-size: var(--fs-sm);
  line-height: 1.5;
}
.xs-connect-msg.err {
  border-color: color-mix(in oklab, var(--danger, #c0392b) 42%, var(--line));
  background: var(--danger-soft, oklch(0.94 0.04 25));
  color: var(--ink);
}
.xs-connect-foot {
  display: flex;
  align-items: baseline;
  gap: 10px 16px;
  flex-wrap: wrap;
}
.xs-connect-foot .hint { flex: 1 1 420px; margin: 0; }
.xs-foot-actions { display: flex; gap: 8px; flex-wrap: wrap; }
.xs-redirect {
  display: grid;
  gap: 10px;
  padding: 14px 16px;
  border: 1px solid var(--line);
  background: var(--surface-2);
}
.xs-redirect p { margin: 0; color: var(--ink-2); font-size: var(--fs-sm); line-height: 1.6; }
.vision-strip {
  display: grid;
  grid-template-columns: auto minmax(0, 1fr) auto;
  align-items: center;
  gap: 14px 18px;
  padding: 12px 18px;
  border: 1px solid var(--ink);
  border-left: 4px solid var(--accent);
  background: var(--surface);
}
.vision-mark {
  width: 30px;
  height: 30px;
  display: grid;
  place-items: center;
  color: var(--accent);
  font-size: 18px;
}
.vision-copy { display: flex; flex-direction: column; gap: 2px; min-width: 0; }
.vision-copy strong { color: var(--ink); font-size: var(--fs-base); }
.vision-copy span { color: var(--ink-2); font-size: var(--fs-sm); line-height: 1.5; }
.vision-note { color: var(--muted); font-size: var(--fs-sm); white-space: nowrap; }
.setup-strip {
  display: grid;
  grid-template-columns: auto minmax(0, 1fr) auto;
  align-items: center;
  gap: 12px 16px;
  padding: 12px 16px;
  border: 1px solid var(--warn, #b7791f);
  background: color-mix(in oklab, var(--warn, #b7791f) 10%, var(--surface));
}
.setup-copy { display: flex; flex-direction: column; gap: 3px; min-width: 0; }
.setup-copy strong { font-size: var(--fs-base); color: var(--ink); }
.setup-copy span { font-size: var(--fs-sm); color: var(--ink-2); line-height: 1.5; }
.vision-hint {
  margin: 0;
  padding: 8px 10px;
  border-left: 3px solid var(--accent);
  background: var(--surface-2);
  color: var(--ink-2);
  font-size: var(--fs-sm);
  line-height: 1.5;
}
.vision-empty { color: var(--warn, #b7791f); font-size: var(--fs-sm); line-height: 1.5; margin: 0; }
/* 分组标题：加工工作 / 素材库检索。用文字层级区分，不加卡片外壳——
   两组之间的差别是「语义上的」，再套一层框只会让页面更碎。 */
.group-head {
  margin: var(--sp-6) 0 var(--sp-2);
  font-size: var(--fs-base);
  font-weight: 600;
  color: var(--ink);
}
.group-head:first-child { margin-top: 0; }
.group-note {
  margin: 0 0 var(--sp-4);
  max-width: 72ch;
  font-size: var(--fs-sm);
  line-height: 1.6;
  color: var(--ink-2);
}
/* 「这个模型是干什么用的」：检索类卡片的核心说明，读一遍就该知道配它能得到什么。
   用背景色块而不是侧边色条——侧边条是装饰，这里要的是「正文的一等公民」。 */
.role-note {
  margin: 0;
  padding: 10px 12px;
  border-radius: var(--r-sm, 6px);
  background: var(--surface-2);
  color: var(--ink-2);
  font-size: var(--fs-sm);
  line-height: 1.6;
}
.role-note code {
  font-family: var(--font-mono);
  font-size: 0.9em;
  padding: 1px 4px;
  border-radius: 3px;
  background: var(--surface-3, rgba(0, 0, 0, 0.06));
}
.mono { font-family: var(--font-mono); font-size: var(--fs-xs); }
.dim { color: var(--muted); margin-top: 2px; }
.detail-row td { background: var(--surface-2); }
.model-detail { display: flex; gap: 28px; flex-wrap: wrap; font-size: var(--fs-sm); color: var(--muted); }
.model-detail b { color: var(--ink-2); margin-right: 8px; }
.protocol-pick { display: flex; align-items: center; gap: 8px; }
.protocol-pick label { color: var(--ink-2); }
/* 展开区：先给结论，再给证据。
   旧版把供应商原始报文当正文铺进来，862 字的 JSON 在 339px 列里撑出 402px，
   整条记录 648px，900px 的屏被一条调用占满。现在扫读层固定在一屏之内，
   原始报文收进折叠块。 */
.call-detail { display: grid; gap: var(--sp-3); font-size: var(--fs-sm); color: var(--muted); padding: 2px 0 4px; }

/* 扫读层：左栏数字，右栏事实。两栏各自吃满宽度，不再把内容都堆在左边
   留出右边一大片空白（那是「没排完」的观感，不是留白）。 */
.call-scan {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 1.15fr);
  gap: var(--sp-6);
  align-items: start;
}
.call-usage { display: flex; align-items: baseline; gap: var(--sp-5); flex-wrap: wrap; }
.call-metric { display: inline-flex; align-items: baseline; gap: 6px; }
.call-metric-label { font-size: var(--fs-xs); color: var(--muted); letter-spacing: .02em; }
/* 数字用等宽 + 大一号：它是这一块的主信息，不该和标签一样重。 */
.call-metric-value {
  font-family: var(--font-mono);
  font-size: var(--fs-xl);
  color: var(--ink);
  font-variant-numeric: tabular-nums;
  line-height: 1.1;
  letter-spacing: -.01em;
}
.call-metric-hint { font-size: var(--fs-xs); color: var(--muted); }
.call-usage-missing { font-size: var(--fs-sm); color: var(--muted); }

.call-side { display: grid; gap: 2px; min-width: 0; }

/* 事实用 dl：标签与值成对，比「标签换行+值」省一半高度。 */
.call-facts {
  display: flex; flex-wrap: wrap; gap: 3px var(--sp-5);
  margin: 0; padding: 0;
  font-size: var(--fs-sm);
}
.call-facts > div { display: flex; align-items: baseline; gap: 5px; min-width: 0; }
.call-facts dt { color: var(--muted); font-size: var(--fs-xs); flex: none; }
.call-facts dd { margin: 0; color: var(--ink-2); min-width: 0; overflow-wrap: anywhere; }
.call-facts dd.mono { font-size: var(--fs-xs); }

/* 失败：一整句结论在前，全文在后。 */
.call-failure {
  border: 1px solid color-mix(in oklab, var(--danger) 32%, var(--line-soft));
  background: var(--danger-soft);
  padding: 8px 10px;
}
.call-failure-head { display: flex; align-items: baseline; gap: 8px; min-width: 0; }
.call-failure-tag {
  flex: none; font-size: var(--fs-xs); font-weight: 600; color: var(--danger);
  letter-spacing: .04em;
}
.call-failure-headline { color: var(--ink); overflow-wrap: anywhere; line-height: 1.5; }
/* 报错块里的「查看完整报错」是这个块的一部分，不是下面新起的一块：
   去掉分隔线、收紧上边距，避免它看起来像报错正文的延续。 */
.call-failure details.call-raw-block { border-top: 0; margin-top: 2px; }
.call-failure details.call-raw-block > summary { padding: 2px 0 0; color: var(--danger); }

.call-group b { display: block; color: var(--ink-2); margin-bottom: 2px; }
.call-group-row {
  display: flex; align-items: center; gap: 10px; flex-wrap: wrap;
  padding: 7px 0; border-top: 1px solid var(--line-soft);
}

/* 折叠的取证块：默认只占一行标题，展开后才是等宽原文。 */
.call-raw-block { border-top: 1px solid var(--line-soft); }
/* 两栏在窄屏叠成一栏：数字在上、事实在下，比左右各挤一半好读。 */
@media (max-width: 860px) { .call-scan { grid-template-columns: minmax(0, 1fr); gap: var(--sp-3); } }
.call-raw-block > summary {
  display: flex; align-items: baseline; gap: 8px;
  padding: 7px 0; cursor: pointer; color: var(--ink-2);
  font-size: var(--fs-sm); list-style: none;
}
/* 自己画三角：默认的 ▶ 在不同字号下位置会飘，而且和全站硬边风格不搭。 */
.call-raw-block > summary::-webkit-details-marker { display: none; }
.call-raw-block > summary::before {
  content: '+'; flex: none; width: 10px;
  font-family: var(--font-mono); font-size: var(--fs-xs); color: var(--muted);
}
.call-raw-block[open] > summary::before { content: '−'; }
.call-raw-block > summary:hover { color: var(--ink); }
.call-raw-len { font-size: var(--fs-xs); color: var(--muted); font-family: var(--font-mono); }
.call-raw {
  margin: 0; padding: 10px 12px; border: 1px solid var(--line-soft);
  background: var(--surface); color: var(--ink); font-family: var(--font-mono);
  font-size: var(--fs-xs); line-height: 1.5; white-space: pre-wrap; overflow-wrap: anywhere;
  max-height: 240px; overflow: auto;
}
.call-pager { justify-content: center; }
.call-filters :deep(.el-select),
.call-filters :deep(.el-input) { max-width: 100%; }
@media (max-width: 620px) {
  .call-filters :deep(.el-select),
  .call-filters :deep(.el-input) { width: 100% !important; }
  .call-filters .grow { display: none; }
  .call-filters .call-total { width: 100%; }
}
.assignment-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: var(--sp-5); }
.assignment-card .ui-panel-head { align-items: flex-start; }
.assignment-card .hint { margin-top: 3px; }
.assignment-body { display: flex; flex-direction: column; gap: 9px; }
.assignment-body label { margin-top: 6px; font-size: var(--fs-sm); color: var(--muted); }
.assignment-body .hint { margin: 2px 0 8px; line-height: 1.5; }
/* 「指定模型 / 留空（不运行）」这一行：分段按钮贴着说明文字，窄屏自动换行 */
.leave-empty { display: flex; align-items: flex-start; gap: 10px; flex-wrap: wrap; }
.leave-empty-note {
  flex: 1 1 160px; min-width: 0;
  font-size: var(--fs-sm); color: var(--muted); line-height: 1.5;
}
.leave-empty-note.warn { color: var(--warn, #b7791f); }
.step-body { display: flex; flex-direction: column; gap: 10px; }
.step-body label { font-size: var(--fs-sm); color: var(--muted); }
.provider-list { display: flex; flex-direction: column; gap: 10px; min-height: 80px; }
.provider-row {
  display: flex; align-items: center; gap: 16px; padding: 12px 14px;
  border: 1px solid var(--line); background: var(--surface-2);
}
.provider-logo { flex: none; width: 28px; height: 28px; display: block; border: 1px solid var(--line); object-fit: contain; }
/* 模型名与厂商标志：标志定宽，文字块吃掉剩余宽度并可省略，长 model_key 不会把
   表格撑破（44 行里有 qwen3.8-27b-uncensored 这种很长的 key）。 */
.model-cell { display: flex; align-items: center; gap: 10px; min-width: 0; }
.model-cell-text { min-width: 0; }
.model-cell-text .strong,
.model-cell-text .dim { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
/* 下拉选项里的标志：40 多个模型平铺时，图形比一串名字更快认出「这是哪家」。 */
.opt-row { display: flex; align-items: center; gap: 8px; min-width: 0; }
.opt-row > span:last-child { overflow: hidden; text-overflow: ellipsis; }
/* 当前生效模型：贴着提示语下面一行，不用卡片（卡片里再套卡片是错的），
   用一条细线分隔 + 小圆角为零的方章式标签，延续印刷感的直角风格。 */
.saved-models { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; margin-top: 2px; }
.saved-label { font-size: var(--fs-xs); color: var(--muted); letter-spacing: .02em; }
.saved-chip {
  display: inline-flex; align-items: center; gap: 6px;
  padding: 2px 7px 2px 5px; min-width: 0;
  border: 1px solid var(--line-soft); background: var(--surface-2);
  color: var(--ink-2); font-size: var(--fs-sm);
}
.saved-chip.fallback { border-style: dashed; }
.saved-name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; max-width: 210px; }
.saved-role { font-size: var(--fs-xs); color: var(--muted); flex: none; }
.provider-main { min-width: 0; flex: 1; }
.provider-main > div:first-child { display: flex; align-items: center; gap: 8px; }
.provider-main .hint { margin-top: 3px; }
.provider-actions { display: flex; gap: 8px; flex: none; flex-wrap: wrap; justify-content: flex-end; }
.provider-metrics { display: flex; gap: 18px; margin-top: 7px; }
.provider-main .err { color: var(--danger, #c0392b); }
.legacy-strip {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px 12px;
  padding: 10px 14px;
  border: 1px solid var(--line);
  background: var(--surface-2);
  color: var(--ink-2);
  font-size: var(--fs-sm);
}
.legacy-strip.warn {
  border-color: var(--warn, #b7791f);
  color: var(--ink);
}
.legacy-assignment {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.discovered-models { border: 1px solid var(--line); background: var(--surface-2); padding: 10px 12px; }
.discovered-models .ui-panel-head { margin-bottom: 8px; }
.model-list { display: flex; flex-wrap: wrap; gap: 6px; max-height: 180px; overflow: auto; }
.metric {
  display: flex; align-items: baseline; gap: 6px; padding: 0; border: 0;
  background: none; cursor: pointer; font: inherit; color: inherit;
}
.metric:hover .metric-value { color: var(--accent); text-decoration: underline; text-underline-offset: 3px; }
/* 充值是个链接，但外观必须和旁边两个指标按钮同一套（不带默认下划线、不断字）。 */
.metric.metric-link { text-decoration: none; cursor: pointer; }
.metric.metric-link .metric-value { display: inline-flex; align-items: center; gap: 2px; }
.metric.metric-link .el-icon { font-size: 0.9em; }
.metric-label { color: var(--muted); font-size: var(--fs-xs); }
.metric-value { font-family: var(--font-mono); font-size: var(--fs-sm); color: var(--ink-2); }
.metric-value.err { color: var(--danger, #c0392b); }
/* 陈旧值不用红色：红色读作「出事了」，而这里只是「这次没问到」。
   用墨色 + 一个「上次」小旗标，数字照旧可信，来源说得清楚。 */
.metric-value.stale { color: var(--ink-2); opacity: 0.72; }
.metric-flag {
  padding: 0 4px;
  border: 1px solid var(--line-soft);
  background: var(--surface-3);
  color: var(--muted);
  font-size: var(--fs-xs);
  line-height: 1.5;
}
.metric:disabled { cursor: progress; }
.metric:disabled .metric-value { color: var(--muted); }
/* 空状态两个按钮并排：主路径（账号登录）与「我真的想用别的供应商」要一眼分得开，
   竖排会读成「先点上面那个，再点下面那个」。 */
.empty-actions { display: flex; gap: 10px; justify-content: center; flex-wrap: wrap; margin-top: 4px; }
.dialog-grid { display: grid; grid-template-columns: minmax(0, 2fr) minmax(0, 1fr); gap: 12px; }
.dialog-grid label { display: block; margin-bottom: 4px; }
.model-picker { margin-top: 12px; border: 1px solid var(--line); background: var(--surface-2); }
.model-picker-head { display: flex; align-items: center; gap: 10px; padding: 9px 12px; border-bottom: 1px solid var(--line-soft); }
.model-picker-empty { padding: 22px 12px; text-align: center; color: var(--muted); font-size: var(--fs-sm); }
.model-picker-list { display: block; max-height: 260px; overflow: auto; padding: 6px 0; }
.model-picker-row { display: flex; align-items: center; gap: 8px; padding: 3px 12px; cursor: pointer; }
.model-picker-row:hover { background: var(--surface); }
.model-name { overflow-wrap: anywhere; }
@media (max-width: 960px) {
  .xs-connect-head { grid-template-columns: auto minmax(0, 1fr); }
  .xs-head-actions { grid-column: 2; justify-content: flex-start; }
  .xs-connect-form { grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); }
  .xs-submit { grid-column: 1 / -1; justify-self: start; }
}
@media (max-width: 620px) {
  .xs-connect-head { grid-template-columns: minmax(0, 1fr); }
  .xs-mark { display: none; }
  .xs-head-actions { grid-column: 1; justify-content: flex-start; }
  .xs-connect-form { grid-template-columns: minmax(0, 1fr); }
  .xs-captcha-row { grid-template-columns: minmax(0, 1fr); }
  .xs-account-actions { margin-left: 0; width: 100%; }
  .xs-account-name { max-width: 100%; }
}
@media (max-width: 1100px) { .assignment-grid { grid-template-columns: 1fr; } }
@media (max-width: 760px) {
  .setup-strip { grid-template-columns: auto minmax(0, 1fr); }
  .setup-strip .ui-btn { grid-column: 1 / -1; justify-self: start; }
}
@media (max-width: 860px) {
  .vision-strip { grid-template-columns: auto minmax(0, 1fr); }
  .vision-note { grid-column: 2; white-space: normal; }
}
</style>
