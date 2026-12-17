# SPDX-License-Identifier: APSL-2.0
# xnu.ko: the APSL side. Out-of-tree, non-GPL module that only uses fki.h.
# XNU_MOD: the module's name, xnuN for hosted system N of several (scripts/xnulinux-boot.sh --slot N)
XNU_MOD ?= xnu
obj-m += $(XNU_MOD).o
$(XNU_MOD)-y := xnu_main.o macho.o adt.o world.o
ccflags-y += -Wno-declaration-after-statement
# the compiler's atomics (the host's events, or'ed into XNU's memory) as instructions here: the calls GCC makes of them
# by default (__aarch64_ldset4_rel and its like) are libgcc's, which a module is not linked with
ccflags-y += $(call cc-option,-mno-outline-atomics)
