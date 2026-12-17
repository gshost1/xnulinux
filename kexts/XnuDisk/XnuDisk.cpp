// SPDX-License-Identifier: APSL-2.0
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
// XnuDisk: the hosted macOS's internal disk, a block storage device whose blocks are a file on the Linux side.
//
// The file is a whole disk as macOS makes one: a GUID partition table and an APFS container (System and Data volumes),
// built on a macOS host with Apple's own tools (scripts/mk-macvm-disk.sh). IOStorageFamily's IOBlockStorageDriver takes
// this device, publishes its media, the GUID partition scheme finds the container partition and APFS mounts its volumes,
// as on a Mac's internal SSD. I/O goes through the host: xnu.ko disk=, LINUX64_CALL_DISK_RW and _SIZE in
// bsd/kern/linux64_host.c, done synchronously (the host reads and writes the file in Linux context): straight into the
// request's memory by physical address (LINUX64_CALL_DISK_RW_PHYS, no lock, so requests on several CPUs run side by side),
// or, for a piece the host cannot reach that way, through a bounce buffer under one lock.
// A write returns once it is in Linux's page cache; a flush (doSynchronize: DKIOCSYNCHRONIZE, which F_FULLFSYNC and the file
// systems' barriers come down to) has the host fsync the file on a thread of its own while this thread sleeps between
// polls for the result (linux64_disk_sync: LINUX64_CALL_DISK_SYNC_START, _SYNC_POLL), so its CPU is free meanwhile.
// IOBlockStorageDevice.h declares some of its virtual methods (doLockUnlockMedia, reportLockability,
// reportPollRequirements, doDiscard) only under TARGET_OS_OSX; the collection's IOStorageFamily is the macOS one, so
// without it this class's vtable is three slots short of the family's and the family's calls land on the wrong methods
// (a PAC failure at the first, reportRemovability, from IOBlockStorageDriver::handleStart).
#include <TargetConditionals.h>
#undef TARGET_OS_OSX
#define TARGET_OS_OSX 1
#include <IOKit/IODeviceTreeSupport.h>
#include <IOKit/IOLib.h>
#include <IOKit/IOLocks.h>
#include <IOKit/IOMemoryDescriptor.h>
#include <IOKit/storage/IOBlockStorageDevice.h>
#include <IOKit/storage/IOStorageProtocolCharacteristics.h>
#include <IOKit/storage/IOStorageDeviceCharacteristics.h>
#include <kern/thread.h>

extern "C" uint64_t linux64_disk_size(void);
extern "C" long linux64_disk_rw(int write, void *buffer, unsigned long length, unsigned long offset);
extern "C" long linux64_disk_sync(void);
extern "C" long linux64_disk_rw_phys(int write, uint64_t phys, unsigned long length, unsigned long offset);

namespace {
constexpr UInt64 kBlockSize = 512;          // the partition table's LBA size as the host tools wrote it
constexpr IOByteCount kBounce = 1024 * 1024; // the largest piece one upcall moves
}

class XnuDisk : public IOBlockStorageDevice {
    OSDeclareDefaultStructors(XnuDisk)
    UInt64 fBlocks = 0, fBlockSize = kBlockSize;
    IOLock *fLock = nullptr;
    uint8_t *fBounce = nullptr;
    volatile bool fPhysIO = true;               // the host moves bytes at physical addresses (LINUX64_CALL_DISK_RW_PHYS)
    char fVendor[8] = "Apple", fProduct[24] = "xnulinux Disk", fRevision[8] = "1.0", fInfo[4] = "";

public:
    bool start(IOService *provider) override;
    static void publishAfterBSD(void *self, wait_result_t);
    void free() override;
    IOReturn doEjectMedia() override { return kIOReturnUnsupported; }
    IOReturn doFormatMedia(UInt64) override { return kIOReturnUnsupported; }
    UInt32 doGetFormatCapacities(UInt64 *capacities, UInt32 max) const override
    {
        if (capacities && max)
            capacities[0] = fBlocks * fBlockSize;
        return 1;
    }
    char *getVendorString() override { return fVendor; }
    char *getProductString() override { return fProduct; }
    char *getRevisionString() override { return fRevision; }
    char *getAdditionalDeviceInfoString() override { return fInfo; }
    IOReturn reportBlockSize(UInt64 *size) override { *size = fBlockSize; return kIOReturnSuccess; }
    IOReturn reportEjectability(bool *ejectable) override { *ejectable = false; return kIOReturnSuccess; }
    IOReturn reportMaxValidBlock(UInt64 *block) override { *block = fBlocks - 1; return kIOReturnSuccess; }
    IOReturn reportMediaState(bool *present, bool *changed) override
    {
        *present = true;
        if (changed)
            *changed = false;
        return kIOReturnSuccess;
    }
    IOReturn reportRemovability(bool *removable) override { *removable = false; return kIOReturnSuccess; }
    IOReturn reportWriteProtection(bool *protect) override { *protect = false; return kIOReturnSuccess; }
    IOReturn getWriteCacheState(bool *enabled) override { *enabled = false; return kIOReturnSuccess; }
    IOReturn setWriteCacheState(bool) override { return kIOReturnSuccess; }
    IOReturn doSynchronize(UInt64, UInt64, IOStorageSynchronizeOptions) override;
    IOReturn doAsyncReadWrite(IOMemoryDescriptor *buffer, UInt64 block, UInt64 nblks, IOStorageAttributes *attributes,
                              IOStorageCompletion *completion) override;
};

OSDefineMetaClassAndStructors(XnuDisk, IOBlockStorageDevice)

bool XnuDisk::start(IOService *provider)
{
    UInt64 bytes = linux64_disk_size();
    if (bytes < 2 * 4096 || !IOBlockStorageDevice::start(provider))
        return false;
    fLock = IOLockAlloc();
    fBounce = (uint8_t *)IOMallocData(kBounce);
    if (!fLock || !fBounce)
        return false;
    // ... or 4096, when the GPT header (LBA 1) is at byte 4096 and not at 512
    if (linux64_disk_rw(0, fBounce, 8, 4096) == 8 && !memcmp(fBounce, "EFI PART", 8) &&
        !(linux64_disk_rw(0, fBounce, 8, 512) == 8 && !memcmp(fBounce, "EFI PART", 8)))
        fBlockSize = 4096;
    fBlocks = bytes / fBlockSize;
    // an internal disk, as the Mac's own: APFS and the system treat the container on it as the boot disk's
    OSDictionary *protocol = OSDictionary::withCapacity(2);
    OSDictionary *device = OSDictionary::withCapacity(2);
    if (protocol && device) {
        OSString *virt = OSString::withCString(kIOPropertyPhysicalInterconnectTypeVirtual);
        OSString *internal = OSString::withCString(kIOPropertyInternalKey);
        OSString *product = OSString::withCString(fProduct);
        OSString *vendor = OSString::withCString(fVendor);
        protocol->setObject(kIOPropertyPhysicalInterconnectTypeKey, virt);
        protocol->setObject(kIOPropertyPhysicalInterconnectLocationKey, internal);
        device->setObject(kIOPropertyProductNameKey, product);
        device->setObject(kIOPropertyVendorNameKey, vendor);
        IORegistryEntry *chosen = IORegistryEntry::fromPath("/chosen", gIODTPlane);
        OSData *medium = chosen ? OSDynamicCast(OSData, chosen->getProperty("disk-medium-type")) : nullptr;
        if (medium && medium->getLength() > 1 && !((const char *)medium->getBytesNoCopy())[medium->getLength() - 1]) {
            OSString *type = OSString::withCString((const char *)medium->getBytesNoCopy());
            if (type)
                device->setObject(kIOPropertyMediumTypeKey, type);
            OSSafeReleaseNULL(type);
        }
        OSSafeReleaseNULL(chosen);
        setProperty(kIOPropertyProtocolCharacteristicsKey, protocol);
        setProperty(kIOPropertyDeviceCharacteristicsKey, device);
        OSSafeReleaseNULL(virt);
        OSSafeReleaseNULL(internal);
        OSSafeReleaseNULL(product);
        OSSafeReleaseNULL(vendor);
    }
    OSSafeReleaseNULL(protocol);
    OSSafeReleaseNULL(device);
    /*
     * The disk is published once the IOBSD resource is (bsd_init's IOKitBSDInit publishes it, then waits for the root
     * disk). Published earlier, it can deadlock the boot: APFS starts the first container's volumes holding its lock and
     * waits there for IOBSD on IOResources, while IOResources' own matching (re-run when IOBSD is published) probes
     * an APFS personality that needs that lock; the main container is never probed and bsd_init waits for its root
     * volume forever (often, on one CPU). A Mac's internal disk sits under its PCIe controller and
     * appears in its own time; ours hangs off IOResources and appears at once.
     */
    thread_t thread;
    retain();
    if (kernel_thread_start(&XnuDisk::publishAfterBSD, this, &thread) == KERN_SUCCESS) {
        thread_deallocate(thread);
    } else {
        release();
        registerService();
    }
    IOLog("XnuDisk: %llu blocks of %llu bytes (%llu MB)\n", fBlocks, fBlockSize, bytes >> 20);
    return true;
}

void XnuDisk::publishAfterBSD(void *arg, wait_result_t)
{
    XnuDisk *self = (XnuDisk *)arg;
    OSDictionary *match = IOService::resourceMatching("IOBSD");
    IOService *bsd = match ? IOService::waitForMatchingService(match) : nullptr;
    OSSafeReleaseNULL(match);
    OSSafeReleaseNULL(bsd);
    self->registerService();
    IOLog("XnuDisk: published after IOBSD\n");
    self->release();
    thread_terminate(current_thread());
}

void XnuDisk::free()
{
    if (fBounce)
        IOFreeData(fBounce, kBounce);
    if (fLock)
        IOLockFree(fLock);
    IOBlockStorageDevice::free();
}

IOReturn XnuDisk::doAsyncReadWrite(IOMemoryDescriptor *buffer, UInt64 block, UInt64 nblks, IOStorageAttributes *,
                                   IOStorageCompletion *completion)
{
    if (!buffer || block + nblks > fBlocks)
        return kIOReturnBadArgument;
    bool write = buffer->getDirection() == kIODirectionOut;
    IOByteCount total = nblks * fBlockSize, done = 0;
    IOReturn status = buffer->prepare();
    if (status == kIOReturnSuccess) {
        while (done < total) {
            // The request's own memory, one physically contiguous segment at a time (no IOMMU mapping: the host reads
            // the CPU's physical address). Anything the host refuses goes through the bounce buffer below, which
            // reports a real I/O error; a host without the call (-ENXIO from linux64_rw) is not asked again.
            IOByteCount segLen = 0;
            addr64_t segPA = fPhysIO ? buffer->getPhysicalSegment(done, &segLen, kIOMemoryMapperNone) : 0;
            if (segPA && segLen) {
                IOByteCount piece = segLen < total - done ? segLen : total - done;
                if (piece > kBounce)
                    piece = kBounce;
                long moved = linux64_disk_rw_phys(write, segPA, piece, block * fBlockSize + done);
                if (moved == (long)piece) {
                    done += piece;
                    continue;
                }
                if (moved == -6) {
                    fPhysIO = false;
                    IOLog("XnuDisk: the host has no physical-address I/O; using the bounce buffer\n");
                }
            }
            IOByteCount piece = total - done < kBounce ? total - done : kBounce;
            IOLockLock(fLock);
            if (write && buffer->readBytes(done, fBounce, piece) != piece) {
                IOLockUnlock(fLock);
                status = kIOReturnIOError;
                break;
            }
            long moved = linux64_disk_rw(write, fBounce, piece, block * fBlockSize + done);
            if (moved != (long)piece) {
                IOLockUnlock(fLock);
                IOLog("XnuDisk: %s of %llu bytes at block %llu failed (%ld)\n", write ? "write" : "read", (UInt64)piece,
                      block + done / fBlockSize, moved);
                status = kIOReturnIOError;
                break;
            }
            if (!write && buffer->writeBytes(done, fBounce, piece) != piece) {
                IOLockUnlock(fLock);
                status = kIOReturnIOError;
                break;
            }
            IOLockUnlock(fLock);
            done += piece;
        }
        buffer->complete();
    }
    IOStorage::complete(completion, status, status == kIOReturnSuccess ? total : done);
    return kIOReturnSuccess;
}

// The whole file to stable storage, whatever range was asked (an fsync has no smaller unit). No lock: the bounce buffer is
// not used, and reads and writes may go on meanwhile. It blocks until the host's fsync ends (seconds on a slow disk):
// every caller is a thread that may sleep (IOMediaBSDClient's ioctls, the eject and shutdown flushes on their threads).
IOReturn XnuDisk::doSynchronize(UInt64, UInt64, IOStorageSynchronizeOptions)
{
    long status = linux64_disk_sync();
    if (status == 0)
        return kIOReturnSuccess;
    IOLog("XnuDisk: the host could not flush the disk (%ld)\n", status);
    return kIOReturnIOError;
}

// Module start/stop for the collection's kext entry; the driver starts through IOKit matching.
#include <mach/kmod.h>
extern "C" {
kern_return_t native_kext_start(kmod_info_t *, void *) { return KERN_SUCCESS; }
kern_return_t native_kext_stop(kmod_info_t *, void *) { return KERN_SUCCESS; }
}
