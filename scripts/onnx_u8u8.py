"""kniv-v7-tiny-en's integer matmuls, made exact on every CPU.

The published plain-int8 graph multiplies uint8 activations (DynamicQuantizeLinear) by int8 weights
(MatMulInteger, "U8S8"). ONNX Runtime's x86 U8S8 kernels on CPUs without VNNI pair-add products into
saturating 16-bit lanes (vpmaddubsw), so the same model gives slightly different numbers, and so
different parses, on different machines (ONNX Runtime quantization docs: "When to try U8U8"; the app's
WebAssembly runtime does exact integer arithmetic). Rewriting each weight w to the uint8 w + 128, and
its zero point z to z + 128, leaves every product (a - za)(w - z) exactly as it was and puts the matmul
on the U8U8 kernel, which accumulates in 32 bits on every CPU. Standard library only: the model file is
read and rewritten at the protobuf level (ModelProto.graph -> GraphProto.initializer -> TensorProto),
changing only the MatMulInteger weights and weight zero points; every other byte is kept.
"""
def _varint(b, i):
    n = s = 0
    while True:
        c = b[i]; i += 1; n |= (c & 0x7F) << s; s += 7
        if c < 0x80: return n, i
def _enc(n):
    n &= (1 << 64) - 1; out = bytearray()
    while True:
        c = n & 0x7F; n >>= 7
        if n: out.append(c | 0x80)
        else: out.append(c); return bytes(out)
def _fields(b):
    i = 0
    while i < len(b):
        start = i; key, i = _varint(b, i); f, w = key >> 3, key & 7
        if w == 0: v, i = _varint(b, i)
        elif w == 1: v = b[i:i + 8]; i += 8
        elif w == 5: v = b[i:i + 4]; i += 4
        elif w == 2: ln, i = _varint(b, i); v = b[i:i + ln]; i += ln
        else: raise ValueError(f"unsupported protobuf wire type {w}")
        yield f, w, v, b[start:i]
def _field(f, w, v):
    if w == 2: return _enc((f << 3) | 2) + _enc(len(v)) + v
    if w == 0: return _enc((f << 3) | 0) + _enc(v)
    raise ValueError("unsupported")
def _strings(b, field):
    return [v.decode("utf-8") for f, w, v, _ in _fields(b) if f == field and w == 2]
INT8, UINT8 = 3, 2
def _tensor(b, kind):
    out = bytearray(); seen_type = False
    for f, w, v, raw in _fields(b):
        if f == 2 and w == 0:
            if v != INT8: raise ValueError("expected an int8 tensor")
            out += _field(2, 0, UINT8); seen_type = True
        elif kind == "weight" and f == 9 and w == 2:
            out += _field(9, 2, bytes(x ^ 0x80 for x in v))
        elif kind == "zero" and f == 5:
            vals = []
            if w == 2:
                j = 0
                while j < len(v): n, j = _varint(v, j); vals.append(n)
            else: vals.append(v)
            vals = [(n - (1 << 64) if n >= 1 << 63 else n) + 128 for n in vals]
            if any(not 0 <= n <= 255 for n in vals): raise ValueError("zero point out of range")
            out += _field(5, 2, b"".join(_enc(n) for n in vals))
        elif kind == "weight" and f == 5:
            raise ValueError("weight stored in int32_data")
        else: out += raw
    if not seen_type: raise ValueError("tensor without data_type")
    return bytes(out)
def _graph(b):
    weights, zeros = set(), set()
    for f, w, v, _ in _fields(b):
        if f == 1 and w == 2:
            op = _strings(v, 4); ins = _strings(v, 1)
            if op == ["MatMulInteger"]:
                if len(ins) < 4 or not ins[3]: raise ValueError("MatMulInteger without a weight zero point")
                weights.add(ins[1]); zeros.add(ins[3])
    out = bytearray(); done = 0
    for f, w, v, raw in _fields(b):
        if f == 5 and w == 2:
            name = (_strings(v, 8) or [""])[0]
            if name in weights: out += _field(5, 2, _tensor(v, "weight")); done += 1; continue
            if name in zeros: out += _field(5, 2, _tensor(v, "zero")); done += 1; continue
        out += raw
    if done != len(weights) + len(zeros): raise ValueError("a MatMulInteger weight is not an initializer")
    return bytes(out), done
def to_u8u8(model):
    out = bytearray(); total = 0
    for f, w, v, raw in _fields(model):
        if f == 7 and w == 2:
            g, total = _graph(v); out += _field(7, 2, g)
        else: out += raw
    return bytes(out), total
