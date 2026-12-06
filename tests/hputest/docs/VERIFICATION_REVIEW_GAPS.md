# HPU IT 验证评审意见（Q1–Q12）对照表

本文记录 2026-11-19 验证注意事项（Q1–Q12）在 `tests/hputest` 中的软件/IT 覆盖归属与硬件/TB 边界，不将主机构建或软件自检结果宣称为 RTL/FPGA 实跑通过。

| 编号 | 评审关注点 | 软件 / IT 用例覆盖 | 需 RTL / 仿真环境配合项 |
|---|---|---|---|
| Q1 | 算子/指令压力测试 | 既有 `02_07`、`02_10`～`02_16`（队列 8+1、连发 1/8/9/32/64、CPU/HPU 混跑）及 `03`～`07` 长算子链 | 保持即可 |
| Q2 | 指令参数字段分解覆盖 | 新增 `02_17_field_decode_matrix`（6-bit 对象号 `p0/p7/p8/p31/p32/p62/p63`、`imm8` `0/1/64/127/192/255`、单 bank mask `0x01..0x10`、Bank5 `0x20+CP=1`、`DSTORE REL=0/1+CP=1`、`PMODLD` 切换） | 非法编码/保留位触发 `dec_err` 需核对 `hpu_decoder.sv` 及 TB monitor |
| Q3 | 计算操作数特殊值/边界值 | 新增 `02_18_operand_edge_values`（`0/1/2/q/2/q-2/q-1` 笛卡尔积覆盖 `PADD` 进位、`PSUB` 借位、`PMUL` 极值归约、`PMAC` 累加及 `imm8` 边界）；保留既有 `00_08` 冒烟基线 | RTL 实跑验证 |
| Q4 | 访存地址/长度边界与越界 | 既有 `02_01`、`02_05` ＋ 新增 `02_19_dma_len_chunk_and_faults`（512 行分块阈值 `511/512/513` 行、`DLOAD len=0` 故障、`DSTORE` 跨窗尾越界故障及窗外哨兵保护） | 非对齐 DMA 及加密 DMAC 内部 burst 由 AXI monitor / DMAC 短测配合 |
| Q5 | `HPU_MEM_BASE` 取值覆盖 | 既有 `01_02` ＋ 新增 `01_10_mem_base_variants`（`+0/+0x100/+0x1000/+0x10000` 基址切换、未对齐影子、非零 `BASE_HI[7:0]`、40-bit 顶端提交与越界恢复） | `hpu_controller.sv:842` 40-bit `base+offset` 进位回绕需 RTL 修复/TB 单独验证；高物理地址真实 DDR 访存需 4GiB+ 内存映射 |
| Q6 | force 注入覆盖率合理性 | 不适用（AM 裸机用例不含 force 注入） | 属外部 VCS/TB 脚本职责 |
| Q7 | allocate/release 同拍竞争 | 新增 `02_20_alloc_release_and_capacity`（紧邻 `DSTORE(REL=1)`/`PFREE` 与同 bank `DLOAD` 复用压力） | 控制器/对象表/DMA 完成事件精确同拍交互需 RTL 波形与定向 TB 配合 |
| Q8 | 资源大于/等于/小于请求量 | 新增 `02_20_alloc_release_and_capacity`（Bank 0 7/8/9 单元与 `bank_mask=0x01` 受限、512 空闲行对齐碎片请求 129 行失败后合并成功、Bank 5 14 槽满载与释放重试） | 多释放口精确同拍需 allocator/controller 联合 TB 确认 |
| Q9 | AXI ID/地址/数据位宽 | 无法仅靠软件绕过 RTL 丢位 | `axi_sram_2to1.sv` 5→4 bit ID 丢位与入口 48→40 bit 地址裁剪需 RTL 修复并在 TB 复验 |
| Q10 | CSR 地址粘连/空洞/背靠背 | 既有 `00_02`/`01_01`/`02_02` ＋ 新增 `01_09_mmio_aliasing_holes_b2b`（Walking-1/交叉图案查粘连、4 KiB RegRouter `0x20..0xffc` 空洞读写、16 轮紧邻背靠背写读与恢复回环） | HPU 本地读口在 `HpuBringup.sv:114` 固定无效，本用例沿 CPU 实际 `TLDeviceBlockInner` MMIO 路径验证 |
| Q11 | 复位期间 IO 无异常翻转 | 无法在 CPU 裸机复位期间执行 | 需 RTL 四态仿真与 TB 断言验证 |
| Q12 | 无复位寄存器功能隐患 | 无法在软件内注入 X 态 | 需 RTL 四态冷/热复位仿真逐模块检查 |
