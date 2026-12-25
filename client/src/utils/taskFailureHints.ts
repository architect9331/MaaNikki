// What to check after a task fails. Task-level messages above it name the failed
// step; these lines list the preconditions users can act on, from docs/manual.md.
const HINTS: Record<string, string> = {
  __MXU_PRETASK__start_game: '可在任务选项中切换启动方式（官方启动器或跳过启动器），或填写 launcher.exe / InfinityNikki.exe 的路径，并确认游戏能手动打开。',
  dig: '请确认美鸭梨挖掘已解锁。',
  zhaoxi: '请确认心愿涉及的地图和能力已解锁，并将朝夕心愿排在幻境挑战之前；小游戏和制作服装类心愿需要手动完成。',
  realm_challenge: '请确认关卡、困难难度和快速挑战已解锁，并清除祝福闪光仓库的筛选。',
  starlight_crystals: '请确认星海地图与无界枢纽已解锁；晶树未完成时查看日志中的存储量与待收获量。',
  xinghai: '请确认星海相关的传送点和能力已解锁；缺分时可查看任务选项中的轮换表。',
  home: '请确认家园已解锁，并在任务选项中设置可用的采星能力方案。',
  monthly_pass: '请确认奇迹之旅入口可用。',
  mailbox: '请确认邮箱页面能正常打开。',
  redeem_codes: '请确认美鸭梨与设置页面能正常打开。',
  weekly_free_gifts: '请确认商城页面能正常打开。',
  weekly_home_shop: '请确认家园与园宝小铺已解锁，且万象星实充足。',
  collector_letter: '请确认商城「收藏家之函」页面能正常打开。',
  monthly_crystal_exchange: '请确认静谧水滴足够兑换。',
  crown: '请确认奇迹之冠已解锁且本期赛事正在开放。',
  blessing_lock: '请清除祝福闪光仓库的筛选后重试。',
};

export function taskFailureHint(taskName: string | undefined): string {
  const specific = taskName ? HINTS[taskName] : undefined;
  const followUp = '仍未解决可使用「导出日志」发到 QQ 群或 Issue。';
  return specific ? `${specific}${followUp}` : `请查看上方的提示。${followUp}`;
}
