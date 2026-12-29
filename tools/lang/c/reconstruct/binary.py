"""What the machine code of a binary shows about its calls."""

import bisect, struct

HEADER, SEGMENT = struct.Struct("<4s2B10x2H4x3QI6H"), struct.Struct("<2I6Q")
X86_64, LOADED, EXECUTABLE = 0x3e, 1, 1
# call and jmp with a 32-bit distance, which counts from the end of the instruction
DIRECT, DIRECT_LENGTH = (0xe8, 0xe9), 5
LANDING = b"\xf3\x0f\x1e\xfa"       # endbr64


class NotX86_64(Exception):
    pass


class Binary:
    """The executable segments of a 64-bit x86 ELF file."""

    def __init__(self, path):
        self.path = path
        with open(path, "rb") as file:
            self.data = file.read()
        if len(self.data) < HEADER.size:
            raise NotX86_64
        magic, elf_class, byte_order, _, machine, _, table, _, _, _, size, count, *_ = HEADER.unpack_from(self.data)
        if (magic, elf_class, byte_order, machine) != (b"\x7fELF", 2, 1, X86_64):
            raise NotX86_64
        self.segments = []      # (address, file offset, size)
        for i in range(count):
            if table + i * size + SEGMENT.size <= len(self.data):
                kind, flags, offset, address, _, file_size, _, _ = SEGMENT.unpack_from(self.data, table + i * size)
                if kind == LOADED and flags & EXECUTABLE:
                    self.segments.append((address, offset, file_size))
        self.segments.sort()

    def offset(self, address):
        """Where the code at this address is in the file, or None if there is none."""
        i = bisect.bisect(self.segments, (address, len(self.data), 0)) - 1
        if i < 0 or not self.segments[i][0] <= address < self.segments[i][0] + self.segments[i][2]:
            return None
        return self.segments[i][1] + address - self.segments[i][0]

    def target(self, return_address):
        """Where the call or jump that ends at this address goes, or None if it is through a pointer.

        The byte could also be in an instruction before a shorter call, but then its distance hardly ever leads to code."""
        start = self.offset(return_address - DIRECT_LENGTH)
        if start is None or start + DIRECT_LENGTH > len(self.data) or self.data[start] not in DIRECT:
            return None
        target = return_address + struct.unpack_from("<i", self.data, start + 1)[0]
        return target if self.offset(target) is not None else None

    def jump(self, address):
        """Where a jump at this address goes, or None if there is none."""
        start = self.offset(address)
        length = {b"\xe9": 5, b"\xeb": 2}.get(self.data[start:start + 1]) if start is not None else None
        return length and address + length + int.from_bytes(self.data[start + 1:start + length], "little", signed=True)

    def after_landing(self, address):
        start = self.offset(address)
        return address + len(LANDING) if start is not None and self.data.startswith(LANDING, start) else address
