/* SPDX-License-Identifier: APSL-2.0 */
// Modified by gshost1 for the xnulinux simulator fork on 2026-12-16.
//
// Portions Copyright (c) 1999-2007 Apple Inc.  All Rights Reserved.
//
// This file contains Original Code and/or Modifications of Original Code as defined in and that are
// subject to the Apple Public Source License Version 2.0 (the 'License').  You may not use this file
// except in compliance with the License.  Please obtain a copy of the License at
// http://www.opensource.apple.com/apsl/ and read it before using this file.
//
// The Original Code and all software distributed under the License are distributed on an 'AS IS'
// basis, WITHOUT WARRANTY OF ANY KIND, EITHER EXPRESS OR IMPLIED, AND APPLE HEREBY DISCLAIMS ALL SUCH
// WARRANTIES, INCLUDING WITHOUT LIMITATION, ANY WARRANTIES OF MERCHANTABILITY, FITNESS FOR A
// PARTICULAR PURPOSE, QUIET ENJOYMENT OR NON-INFRINGEMENT.  Please see the License for the specific
// language governing rights and limitations under the License.
/* User space stand-in for <linux/module.h> (see ../test.c): what xnu_main.c uses of the module ABI. */
#pragma once
#define module_param(name, type, perm)
#define module_param_named(name, value, type, perm)
#define module_param_array(name, type, nump, perm)
#define module_init(fn)
#define module_exit(fn)
#define MODULE_LICENSE(x)
#define MODULE_DESCRIPTION(x)
#define __init
#define __exit
#define READ_ONCE(x) (*(volatile __typeof__(x) *)&(x))
#define WRITE_ONCE(x, v) (*(volatile __typeof__(x) *)&(x) = (v))
#define likely(x) __builtin_expect(!!(x), 1)
#define unlikely(x) __builtin_expect(!!(x), 0)
#define __always_inline inline __attribute__((always_inline))
void test_bug(void) __attribute__((noreturn));
#define BUG() test_bug()
