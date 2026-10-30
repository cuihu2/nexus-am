.section entry, "ax"
.globl _start
.type _start, @function

_start:
  # No C call, stack spill or TLS access before the two-hart bootstrap.
  csrw mie, zero
  li t0, 8
  csrc mstatus, t0
  csrr a0, mhartid
  li t0, 2
  bgeu a0, t0, .Lboot_fail
  mv s0, zero
  li t0, 0x2000
  csrs mstatus, t0
  csrwi fcsr, 0

  bnez a0, .Lwait_bss
  la t0, _bss_start
  la t1, _bss_end
.Lclear_bss:
  bgeu t0, t1, .Lbss_cleared
  sd zero, 0(t0)
  addi t0, t0, 8
  j .Lclear_bss
.Lbss_cleared:
  fence rw, rw
  la t0, _dual_bss_ready
  li t1, 1
  sw t1, 0(t0)
  j .Lbss_ready
.Lwait_bss:
  la t0, _dual_bss_ready
  # Bounded even if the cycle counter stops.
  li t2, 100000000
.Lpoll_bss:
  lw t1, 0(t0)
  bnez t1, .Lbss_ready
  addi t2, t2, -1
  bnez t2, .Lpoll_bss
  j .Lboot_fail
.Lbss_ready:
  fence r, rw
  bnez a0, .Lhart1_storage
  la tp, _dual_tls_begin
  la sp, _dual_stack_hart0_top
  j .Linit_tls
.Lhart1_storage:
  la tp, _dual_tls_hart1
  la sp, _dual_stack_hart1_top
.Linit_tls:
  la t0, _tdata_begin
  la t1, _tdata_end
  mv t2, tp
.Lcopy_tdata:
  bgeu t0, t1, .Lzero_tbss_begin
  lbu t3, 0(t0)
  sb t3, 0(t2)
  addi t0, t0, 1
  addi t2, t2, 1
  j .Lcopy_tdata
.Lzero_tbss_begin:
  la t1, _tbss_end
.Lzero_tbss:
  bgeu t0, t1, .Ltls_ready
  sb zero, 0(t2)
  addi t0, t0, 1
  addi t2, t2, 1
  j .Lzero_tbss
.Ltls_ready:
  # Local-exec address: never write the shared ELF TLS template.
  lui t0, %tprel_hi(hpu_dual_hart)
  add t0, t0, tp, %tprel_add(hpu_dual_hart)
  sw a0, %tprel_lo(hpu_dual_hart)(t0)
  fence rw, rw
  call _trm_init
.Lboot_fail:
  li a0, 2
  .word 0x0005006b
  j .Lboot_fail
.size _start, .-_start

# Initialized data, never an uncleared BSS/RAM release flag.
.section .data.dual_boot, "aw", @progbits
.balign 4
.globl _dual_bss_ready
_dual_bss_ready:
  .word 0
