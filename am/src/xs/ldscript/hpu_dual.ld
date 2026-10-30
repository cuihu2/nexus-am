ENTRY(_start)
SECTIONS {
  . = 0x80000000;
  .text : { KEEP(*(entry)) *(.text .text.*) }
  .rodata : { *(.rodata .rodata.*) }
  .data : { *(.data .data.* .sdata .sdata.*) }
  .bss ALIGN(8) (NOLOAD) : {
    _bss_start = .;
    *(.bss .bss.* .sbss .sbss.* .scommon) *(COMMON)
    . = ALIGN(8);
    _bss_end = .;
  }
  .tdata ALIGN(0x1000) : {
    _tdata_begin = .;
    *(.tdata .tdata.*)
    _tdata_end = .;
  }
  .tbss (NOLOAD) : { *(.tbss .tbss.* .tcommon) _tbss_end = .; }
  _tls_size = _tbss_end - _tdata_begin;
  _dual_tls_stride = 0x100000;
  _dual_stack_stride = 0x40000;
  . = ALIGN(MAX(., _tbss_end), 0x1000);
  .dual_tls (NOLOAD) : {
    _dual_tls_begin = .;
    . += _dual_tls_stride;
    _dual_tls_hart1 = .;
    . += _dual_tls_stride;
    _dual_tls_end = .;
  }
  .dual_stacks ALIGN(0x1000) (NOLOAD) : {
    _dual_stack_begin = .;
    . += _dual_stack_stride;
    _dual_stack_hart0_top = .;
    _dual_stack_hart1_bottom = .;
    . += _dual_stack_stride;
    _dual_stack_hart1_top = .;
    _dual_stack_end = .;
  }
  _stack_top = _dual_stack_begin;
  _stack_pointer = _dual_stack_end;
  end = .; _end = end; _heap_start = ALIGN(end, 0x1000);
  _pmem_start = 0x80000000; _pmem_end = 0xa0000000;
  ASSERT(_tls_size <= _dual_tls_stride, "dual TLS exceeds its per-hart 1MiB slot")
  ASSERT(MAX(ALIGNOF(.tdata), ALIGNOF(.tbss)) <= 0x1000, "dual TLS alignment exceeds slot alignment")
  ASSERT(_dual_tls_end <= _dual_stack_begin, "dual TLS/stack regions overlap")
  ASSERT(_heap_start < 0x87000000, "ELF/TLS/stack overlap smoke DDR")
}
