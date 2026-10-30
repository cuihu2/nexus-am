# 双HPU专用实验分支

## 基线与边界

分支：`1030-dual-hpu-it`。单核基点：`631f9970003b27ca82eb13549c830c02bea78215`；inline-asm固定`cfee951e4056660e521d55a3535d82335a49bb08`。本轮参考用户提供的`DUAL_HPU_SOFTWARE_COMPILER_HANDOFF_20261030.md`和`software.patch`，将其中8个可结束冒烟及07_21的局部适配扩展到原有清单，不改master。

这里的双核是两个完整独立任务并发：CPU0驱动HPU0，CPU1驱动HPU1。两核执行同一ELF、同一main和同一套只读输入/golden模板，各自准备、执行、检查私有运行数据。不是一次HMUL图跨两HPU切分，不承诺单任务延迟减半。

默认109项不变：00冒烟11、01连接8、02边界16、03指令9、04算子6、05算法库15、06应用8、07性能36；另保留6项可选API诊断。每项只交付一对ELF/BIN，不按hart复制下载包。03～05仍为N1024/level4，07仍为N1024/N8192、三算法、level4。目录、编号、算术指令及参考值不重新编排。

此分支按交接的“不预装”要求使用端到端性能基线，不混入master的安全预加载、连续主体窗口及其统计。软件构建、ELF检查和pthread协调测试不是双核RTL通过；没有实测数值时不填写cycle或10×加速比。

## 两路硬件映射

| 项目 | hart0/HPU0 | hart1/HPU1 |
|---|---|---|
| CSR base | 0x08000000 | 0x08001000 |
| PLIC source | 257 | 258 |
| PLIC S context | 1 | 3 |
| PLIC M context | 0 | 2 |
| 00～06 DDR基址 | 0x87000000 | 0x8b000000 |
| 07 DDR基址 | 0x90000000 | 0x94000000 |

PLIC基址仍为0x3c000000，priority下标为source-1。CSR寄存器offset两路相同。每路DDR间隔64MiB，含guard的镜像必须完整放在该跨度内，并检查hart1末端不超过512MiB IT RAM的0xa0000000。DLOAD/DSTORE参数仍是相对各自BASE的line offset/count，不能再加DDR绝对地址。custom0/custom1区分命令种类，不选择HPU编号。

硬件需实际启用第二个CPU/HPU pair，并让两个hart从同一0x80000000入口加载本ELF；该分支不会代替RTL的ENABLE_SECOND_PAIR配置。共享协调区使用acquire/release原子操作，硬件一致性与IRQ路由仍需真实双核RTL验证，不能由主机线程测试推出。

## 启动、私有状态与完成

- 专用`riscv64-xs-hpu-dual`架构、链接脚本、AM/klib归档与单核分开；使用local-exec TLS、禁用relax。
- 汇编先初始化共享BSS和每核TLS再进入C。共享BSS仅leader清零；TLS和栈分别隔离，TLS每核1MiB、栈每核256KiB，链接器约束全部保留区不覆盖DDR。不能沿用原9项补丁32KiB TLS上限，因为完整边界用例的私有缓冲可超过该上限。
- hart ID只在M态读取，S态使用已初始化的TLS身份。每核CTE注册表、trap保存区、IRQ计数/现场、trace、shadow、权限bitmap和可变参考缓冲独立；只读模板共享。
- 只有leader在两个main前初始化共享PLIC（258 sources、4 contexts）；每核CTE只安装自己的CSR/异常入口，不清空对方context。仍使用真实claim、HPU W1C、complete和故障检查。
- 首发前执行可重复、带失败传播的generation屏障。03_08每轮重新同步，不能第二次直接穿过一次性布尔屏障。barrier/done返回非0时，调用者退出失败，不继续发令。
- 每核执行原始结果、guard、只读区及状态检查。只有leader确认两核原返回值均为0、且协调无abort，才输出整体PASS并发成功结束；secondary不能抢先成功结束仿真。一核早退失败或缺失必须有界失败，不能让另一核无限等候。

软件等待预算不覆盖CPU已经阻塞在custom发令的情况。该场景仍需RTL watchdog或仿真全局超时兜底；不得把预算调大当成已经修好死锁。

## 07性能口径

每核顺序：准备/参数检查/配置/IRQ武装→双核放行屏障→读取本核start→完整DLOAD/计算/DSTORE/PSYNC与真实IRQ等待→读取本核end→发布program_done→关闭IRQ→原始自检。

`issue_to_irq_done_v1`统计每个任务本核end-start，包含DLOAD/DSTORE，不含前后准备、屏障和自检。两核时间戳不互减。`release_to_both_irq_done_v1`由CPU0同一计数器，从发布放行之前量到看到双方完成通知之后，是jobs=2的批次口径，含通知观察开销。两者不得混称为单任务延迟。

只有两核原自检全部通过才发布verified性能汇总。正确性/并发测试暂用相同只读模板；不冒充不同输入扰动的完整跨核隔离压力矩阵。CPU对照需明确同样的两个任务、N、Q/P、RNS分量、输入、精度、golden和计时范围，并说明频率，不能拿不同工作量或不同hart的时间戳计算加速比。

主机协调测试的clock来自单调ns，只能证明同步/超时/错误传播，不能解析为HPU硬件周期。

## 特殊用例与判定

`00_01_dload_hold`保持首发后驻留，用于波形，不期待整体PASS；`00_11_return_1`保持故意非零退出。00_02、02_02纯MMIO及00_10/00_11返回探针不要求不存在的custom发令屏障，但仍经过双hart boot。非07不伪造program_done(0,0)性能。

正常用例必须有两核BOOT、两核原结果、leader整体PASS和仿真成功退出，且没有断言、BAD TRAP、FAULT、timeout或FAIL。某个hart单独的旧PASS不够。性能项还需两条lane记录和一条jobs=2的pair记录，case身份一致，verified=1。实验条件、波形及RTL版本由实际IT环境记录，不能将交接时“尚未跑通”的状态更新为通过。

## 构建

```bash
git switch 1030-dual-hpu-it
git submodule update --init tests/hputest/third_party/inline-asm
make -C tests/hputest list
make -C tests/hputest all OUTPUT_ROOT=/disk/hpu/dual-all
make -C tests/hputest group GROUP=07 OUTPUT_ROOT=/disk/hpu/dual-perf
make -C tests/hputest one CASE_ID=00_04_psync_irq OUTPUT_ROOT=/disk/hpu/dual-irq
make -C tests/hputest api OUTPUT_ROOT=/disk/hpu/dual-api
make -C tests/hputest silent OUTPUT_ROOT=/disk/hpu/dual-silent

# 仅作显式单核对照，使用不同输出目录/架构归档
make -C tests/hputest all ARCH=riscv64-xs OUTPUT_ROOT=/disk/hpu/single-control
```

分支CI只上传短名`hpu-dual`运行包，00～07目录内仅ELF/BIN；本地默认对应`hpu-dual.zip`。保留指令、嵌入镜像、TLS/栈/DDR边界和实际成功路径校验，不能为通过编译而删除原门禁。

UART统计示例：

```bash
python3 tests/hputest/scripts/parse_dual.py run.log \
  --case 07_21_ckks_hmul_reline_l4_n8192 \
  --revision 'AM=<本批commit>; inline-asm=cfee951; RTL=<实测commit>' \
  --output /disk/hpu/dual-results
```

解析输出分开保存逐核与pair统计；只核验日志协议，不证明仿真器进程成功退出。外部失败、BAD TRAP、断言或截断日志不能用已有UART PASS豁免。
