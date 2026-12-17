# SPDX-License-Identifier: APSL-2.0
# Modified by gshost1 for the xnulinux simulator fork on 2026-12-16.
#
# Portions Copyright (c) 1999-2007 Apple Inc.  All Rights Reserved.
#
# This file contains Original Code and/or Modifications of Original Code as defined in and that are
# subject to the Apple Public Source License Version 2.0 (the 'License').  You may not use this file
# except in compliance with the License.  Please obtain a copy of the License at
# http://www.opensource.apple.com/apsl/ and read it before using this file.
#
# The Original Code and all software distributed under the License are distributed on an 'AS IS'
# basis, WITHOUT WARRANTY OF ANY KIND, EITHER EXPRESS OR IMPLIED, AND APPLE HEREBY DISCLAIMS ALL SUCH
# WARRANTIES, INCLUDING WITHOUT LIMITATION, ANY WARRANTIES OF MERCHANTABILITY, FITNESS FOR A
# PARTICULAR PURPOSE, QUIET ENJOYMENT OR NON-INFRINGEMENT.  Please see the License for the specific
# language governing rights and limitations under the License.
# xnu.ko: the APSL side. Out-of-tree, non-GPL module that only uses fki.h.
# XNU_MOD: the module's name, xnuN for hosted system N of several (scripts/xnulinux-boot.sh --slot N)
XNU_MOD ?= xnu
obj-m += $(XNU_MOD).o
$(XNU_MOD)-y := xnu_main.o macho.o adt.o world.o
ccflags-y += -Wno-declaration-after-statement
# the compiler's atomics (the host's events, or'ed into XNU's memory) as instructions here: the calls GCC makes of them
# by default (__aarch64_ldset4_rel and its like) are libgcc's, which a module is not linked with
ccflags-y += $(call cc-option,-mno-outline-atomics)
