"""Allowlisted account admission reasons, shared by receipt checks and UI."""
ACCOUNT_ISSUES = {
    'HOOK_RESET_CHOICE_REQUIRED': ('请确认重绑用途', '请在运营后台选择「延用微信」或「换绑微信」。'),
    'HOOK_REINSTALL_ORIGINAL_ACCOUNT_REQUIRED': ('请登录原工作微信', '请选择原来绑定的微信扫码登录。'),
    'HOOK_RDV_SETTLEMENT_REQUIRED': ('等待原任务核对', '原任务或发送回执完成核对后再开始接单。'),
    'HOOK_REINSTALL_ORIGINAL_PROFILE_REQUIRED': ('请恢复原微信配置', '退出 Worker 和工作微信，运行 Restore-Original-WeChat.cmd，再从桌面 Work WeChat 登录原微信并打开 Worker。'),
    'HOOK_RDV_PREPARATION_REQUIRED': ('请先准备新工作微信', '使用换号准备入口完成准备后再绑定。'),
    'HOOK_RDV_NEW_ACCOUNT_REQUIRED': ('仍登录了原工作微信', '请登录本次准备的新微信。'),
    'HOOK_RDV_ACCOUNT_ALREADY_PREPARED': ('该微信已有准备记录', '原记录保留，请核对账号，暂不接单。'),
    'HOOK_RDV_ALLOCATION_MISSING': ('微信配置记录未找到', '原记录保留，请检查后台连接和安装配置。'),
    'HOOK_RDV_CONFIGURATION_MISMATCH': ('微信启动配置不一致', '原记录保留，暂不接单。'),
    'HOOK_SALES_DISABLED': ('销售账号已停用', '请联系管理员。'),
    'HOOK_WORKER_DISABLED': ('Worker 已停用', '请联系管理员。'),
    'HOOK_SALES_BINDING_REQUIRED': ('销售绑定尚未确认', '请联系管理员核对销售绑定和启用状态。'),
    'HOOK_CLIENT_BINDING_REQUIRED': ('客户端绑定尚未确认', '请联系管理员核对客户端绑定。'),
    'HOOK_SALES_BINDING_CHANGED': ('销售绑定已变化', '请联系管理员核对原绑定后处理。'),
    'HOOK_ACCOUNT_CHANGED': ('工作微信账号与原绑定不一致', '请联系管理员核对账号及原绑定。'),
    'HOOK_ACCOUNT_EPOCH_MISMATCH': ('工作微信绑定凭证不一致', '请联系管理员核对原绑定凭证。'),
    'HOOK_ACCOUNT_ALREADY_BOUND': ('工作微信已绑定其他 Worker', '请联系管理员核对账号归属。'),
    'HOOK_CONTEXT_REQUIRED': ('工作微信账号信息尚未确认', '请联系管理员检查客户端与后台的配套配置。'),
    'HOOK_LOGIN_REQUIRED': ('工作微信尚未登录', '请先登录原工作微信，客户端会重新检查。'),
}


def account_block_code(reason):
    # Unknown/legacy reasons must never be interpreted as disabled or permitted.
    return reason if isinstance(reason, str) and reason in ACCOUNT_ISSUES else 'HOOK_ACCOUNT_NOT_CONFIRMED'


class HookAccountConfirmationError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)
