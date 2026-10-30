# 07组性能口径

本文件属于`1030-dual-hpu-it`分支，基于非预加载的`631f9970/cfee951`。两个hart各运行一份完整任务，不采用master的连续主体profiling口径。双核启动/内存/验收详见[DUAL_HPU.md](DUAL_HPU.md)。

07保留36项：N1024与N8192各18项；每个N包括CKKS/BFV/BGV的KeySwitch、HADD、HMUL+Reline、Reline、Rescale/ModSwitch、Rotate。所有输入level均为4，不含特殊P。

BGV不再沿用原Q3基线：当前显式生成Q4/P1，重新生成输入、评估数据、程序及SEAL golden。其metadata标明与旧L3基线参数不相等；不能把旧L3性能或通过结论记到新L4用例上。CKKS/BFV保持原L4参数配方。

## 独立源码与计时

源码位于`src/07_performance/01_n1024/<case_id>.c`或`02_n8192/<case_id>.c`；同名`.asm`与`.noopt.asm`仍为原单核算术序列。每个ELF由两hart并发各执行一次，不串行混装参数，不重新编码另一套HPU指令。

1. 计时前准备/clean镜像，做preflight，配置MMIO并等待COMMIT生效；配置并武装CPU/PLIC外部中断，确认事件数为0。
2. 两核通过可重复issue barrier并确认成功后，各自读取`cycle_start=perf_cycle_read()`。
3. 具体发令入口执行DLOAD、计算、DSTORE及末尾唯一PSYNC。
4. 本核ISR claim source257/258，检查并清本地HPU电平，再complete本核context。主程序确认真实ISR、VALID/非BUSY/无fault后读取本核`cycle_end`；仅MMIO IRQ=1不算完成。
5. 停表后调用并检查program_done，CPU0用自己的clock记录双方完成通知均可见的pair端点；此同步不计入各核latency。随后关闭本核IRQ，核对一次事件及原golden、只读区、guard。
6. 每核原PASS只表示单路正确；只有leader汇合两个原rc=0且无abort，才能整体PASS并打印verified性能汇总。

底层为`fence rw,rw; rdcycle`，不是循环次数。`mcounteren`开放cycle访问，不是开启timer中断。指标`issue_to_irq_done_v1`及`completion=plic_irq`包含CPU发令、DMA、计算、中断服务和CPU观察完成，不是纯HPU核心cycle；不包含准备、IRQ配置、参数检查、golden/guard比较及UART。旧`issue_to_done_v2`是MMIO轮询口径，解析器拒绝混入新样本。

每核latency仅计算该hart的end-start，不能跨hart相减。`release_to_both_irq_done_v1`为CPU0同一clock的jobs=2批次完成口径，包含放行与通知观察开销；不是单任务跨两HPU加速，也不与单路latency混算。主机pthread协调测试以ns计时，明确不是硬件cycle。

固定单asm、x11复用保持，数据按NTT ABI v4重新生成；错误分支在计时窗外带具体C文件/行号。实际ELF门禁核对所有成功路径的IRQ武装、两次读cycle、事件/终态检查及调用顺序。

## 构建与统计

```bash
make -C tests/hputest performance OUTPUT_ROOT=/disk/hpu/perf
make -C tests/hputest performance N=8192 SCHEME=bgv OUTPUT_ROOT=/disk/hpu/bgv-8192
make -C tests/hputest performance VARIANT=noopt OUTPUT_ROOT=/disk/hpu/noopt
python3 tests/hputest/scripts/parse_dual.py run1.log run2.log \
  --output /disk/hpu/results --revision 'AM=<本批commit>; inline-asm=cfee951; RTL=<实测commit>'
```

默认optimized；noopt单独显式构建，不打重复默认包。静默版本保留RAM中的cycle端点，但不输出UART性能样本。

双核解析要求两路唯一BOOT且CSR/IRQ/context/stride正确，两路同一case的START/原PASS、leader RESULT/整体PASS及完整lane/pair性能。缺一核、重复事件、错case、已报告失败或整体PASS之后出现fatal均拒绝；不能把单核PASS当整体通过。UART解析不能证明进程exit0，RTL通过仍需外部仿真器成功退出及对应环境验收。

不同AM/RTL/参数不得混合平均；`noopt_over_optimized`是调度对照，不是CPU/HPU加速比。CPU对照须使用相同实际Q/P、输入、scale、CF、旋转参数及两个完整任务的工作量，说明CPU/HPU资源数量、频率和计时口径。模型耗时不能当硬件cycle，未实测不填写加速比。
