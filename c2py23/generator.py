"""C code generator for c2py23.

Transpiles a parsed ModuleDef AST into a compilable CPython C extension.
Uses the CBuilder class to enforce structural invariants at emit time:
buffer acquires are paired with releases, GIL saves with restores,
output scalars with NULL checks and PyTuple_SetItem.
"""

from __future__ import print_function

import sys

from c2py23 import __version__
from c2py23.parser import (
    Var,
    Attr,
    Subscript,
    IntLit,
    StrLit,
    Compare,
    BinOp,
    UnaryOp,
    COverload,
    _FORMAT_CHAR_TO_NAME,
    _escape_c_str,
    _float_literal,
    _is_ptr_expr,
    _is_simple_expr,
    _expr_refers_to,
    _expr_to_c,
    _expr_to_source,
    expr_has_checked_arith,
    _extract_fmt_from_expr,
    _extract_itemsize_from_expr,
    parse_expr,
)
from c2py23.invariant_checker import verify_c_invariants

# Value range of each C integer receiver narrower than 64 bits.  A map
# expression built from Py_ssize_t buffer attributes (.len, .n, .shape[i], ...)
# or from a scalar int (held as long long) is range-checked against these
# bounds before the call, so an oversized value raises ValueError instead of
# being silently truncated.  Bounds are C expressions compared as long long;
# MSVC < 2010 has no <stdint.h> limit macros, so fixed-width bounds are
# literals.
#
# size_t, intptr_t, ptrdiff_t, int64_t and uint64_t hold every Py_ssize_t
# value on every platform (Py_ssize_t is 32-bit on ILP32 and 64-bit on LP64 and
# LLP64), so a buffer larger than 2 GiB can be passed in one go.  A scalar int
# is long long, though, which a 32-bit pointer-width receiver cannot hold: see
# _WIDE_INT_ROUND_TRIP.  _Bool, float and double convert by value, not by
# truncation.
_NARROW_INT_RANGE = {
    "int": ("INT_MIN", "INT_MAX"),
    "int32_t": ("INT_MIN", "INT_MAX"),
    "int16_t": ("-32768", "32767"),
    "int8_t": ("-128", "127"),
    "char": ("CHAR_MIN", "CHAR_MAX"),
    "uint32_t": ("0", "4294967295"),
    "uint16_t": ("0", "65535"),
    "uint8_t": ("0", "255"),
}

# Receivers whose width depends on the platform (or that are unsigned 64-bit),
# checked by round trip instead of by bounds: no limit macro is needed, and the
# check folds away wherever the receiver holds every long long.  The value is
# a C format string over the raw expression {0}.  Unsigned receivers also
# reject negatives, so -1 never wraps to SIZE_MAX on one platform and raises
# on another.  Signed receivers hold every Py_ssize_t, so they are only
# checked when a scalar int (long long) feeds the expression.
_WIDE_INT_ROUND_TRIP = {
    "intptr_t": "(long long)(intptr_t)({0}) != (long long)({0})",
    "ptrdiff_t": "(long long)(ptrdiff_t)({0}) != (long long)({0})",
    "size_t": "(long long)({0}) < 0 || (unsigned long long)(size_t)({0}) != (unsigned long long)({0})",
    "uint64_t": "(long long)({0}) < 0",
}

# Python conversion for each C scalar output type.
_OUTPUT_FROM_C = {
    "int": "PyLong_FromLong((long){0})",
    "int8_t": "PyLong_FromLong((long){0})",
    "int16_t": "PyLong_FromLong((long){0})",
    "int32_t": "PyLong_FromLong((long){0})",
    "uint8_t": "PyLong_FromLong((long){0})",
    "uint16_t": "PyLong_FromLong((long){0})",
    "char": "PyLong_FromLong((long){0})",
    "_Bool": "PyLong_FromLong((long){0})",
    "uint32_t": "PyLong_FromUnsignedLongLong((unsigned long long){0})",
    "int64_t": "PyLong_FromLongLong((long long){0})",
    "intptr_t": "PyLong_FromLongLong((long long){0})",
    "ptrdiff_t": "PyLong_FromLongLong((long long){0})",
    "uint64_t": "PyLong_FromUnsignedLongLong((unsigned long long){0})",
    "size_t": "PyLong_FromUnsignedLongLong((unsigned long long){0})",
    "float": "PyFloat_FromDouble((double){0})",
    "double": "PyFloat_FromDouble((double){0})",
    # An opaque-pointer return (`void *` / `const void *`) is delivered to
    # Python as a bare-address int.  A NULL pointer gives Python 0.  The
    # explicit (void *) cast keeps pythonh mode (which calls the real CPython
    # PyLong_FromVoidPtr) const-correct; the dlsym macro casts anyway.
    "void *": "PyLong_FromVoidPtr((void *)({0}))",
    "const void *": "PyLong_FromVoidPtr((void *)({0}))",
}


def _is_ptr_ret(ret):
    """True if a C return type is an opaque pointer returned to Python as int."""
    return ret in ("void *", "const void *")


def _is_value_ret(ret):
    """True if a C return type yields a Python value (anything but void)."""
    return ret in ("int", "float", "double") or _is_ptr_ret(ret)


def _int_literal(value):
    """C literal for a Python int in the int64 range (C89-safe, no suffix)."""
    value = int(value)
    if -2147483648 <= value <= 2147483647:
        return str(value)
    if value == -9223372036854775808:
        return "(-(long long)9223372036854775807 - 1)"
    return "((long long){0})".format(value) if value > 0 else "(-(long long){0})".format(-value)


def _expr_needs_range_check(expr, scalar_params):
    """True if a map expression is integer-valued and may exceed a narrow C int.

    Buffer lengths, shapes and strides are Py_ssize_t and int scalars are long
    long, so any of them can overflow a narrow receiver.  ndim, axis numbers
    and literals cannot.  Pointers and float-valued expressions are not
    integer counts and are never range-checked.
    """
    scalar_types = dict((p.name, p.pytype) for p in scalar_params)

    def walk(e):
        # Returns (wide, non_int).
        if isinstance(e, Var):
            if scalar_types.get(e.name) == "int":
                return True, False
            return False, e.name in scalar_types
        if isinstance(e, Attr):
            if e.attr in ("len", "n", "itemsize", "slow_dim", "fast_dim", "plane_n"):
                return True, False
            if e.attr in ("ndim", "slow_axis", "fast_axis", "nplanes", "is_dense", "is_tuple"):
                return False, False
            return False, True
        if isinstance(e, Subscript):
            if isinstance(e.obj, Attr) and e.obj.attr == "plane":
                return False, True
            return True, False
        if isinstance(e, IntLit):
            return False, False
        if isinstance(e, UnaryOp):
            return walk(e.operand)
        if isinstance(e, BinOp):
            lw, ln = walk(e.left)
            rw, rn = walk(e.right)
            return lw or rw, ln or rn
        return False, True

    wide, non_int = walk(expr)
    return wide and not non_int


def _expr_uses_int_scalar(expr, scalar_params):
    """True if a map expression reads a scalar int parameter (held as long long)."""
    int_names = set(p.name for p in scalar_params if p.pytype == "int")

    def walk(e):
        if isinstance(e, Var):
            return e.name in int_names
        if isinstance(e, UnaryOp):
            return walk(e.operand)
        if isinstance(e, BinOp):
            return walk(e.left) or walk(e.right)
        return False

    return walk(expr)


def _func_uses_checked_arith(func, scalar_params):
    """True if any check, when: or map: expression of `func` sets _c2py_ovf."""
    exprs = list(func.checks)
    for ol in func.overloads:
        exprs.append(ol.when_expr)
        exprs.extend(ol.map_exprs.values())
    return any(expr_has_checked_arith(e, scalar_params) for e in exprs)


def _ovf_raise_lines(func_name, what):
    """C lines raising ValueError when integer arithmetic overflowed."""
    return [
        "if (_c2py_ovf) {",
        "    PyErr_SetString(PyExc_ValueError,",
        '        "{0}: integer overflow or division by zero in {1}");'.format(func_name, _escape_c_str(what)),
        "    return NULL;",
        "}",
    ]


def _when_cond(ol, when_c, scalar_params):
    """Dispatch condition; an overflowing when: enters its branch to raise."""
    if expr_has_checked_arith(ol.when_expr, scalar_params):
        return "(" + when_c + ") || _c2py_ovf"
    return when_c


def _when_ovf_lines(ol, scalar_params, func_name):
    """Raise lines for the branch an overflowing when: entered (see _when_cond)."""
    if not expr_has_checked_arith(ol.when_expr, scalar_params):
        return []
    return _ovf_raise_lines(func_name, "when: " + _expr_to_source(ol.when_expr))


def _is_plane_ptr_expr(expr, buf_name=None):
    """True if expr is `<buf>.plane[k]` (or for a specific buf_name)."""
    if not (
        isinstance(expr, Subscript)
        and isinstance(expr.obj, Attr)
        and expr.obj.attr == "plane"
        and isinstance(expr.obj.obj, Var)
    ):
        return False
    if buf_name is not None:
        return expr.obj.obj.name == buf_name
    return True


def _align_lines(func, cparams, map_exprs, buf_params):
    """Alignment checks for one C call: every pointer parameter mapped to
    exactly <buf>.ptr or <buf>.plane[k] needs the buffer aligned to sizeof
    its C pointee type.
    The requirement comes from the C parameter, not from the buffer's
    itemsize: a uint64 buffer may sit at any address when it is passed as
    char * or void *, and bytes reinterpreted as double * (check_format:
    false) still have to be 8-aligned.  void * needs nothing; a 1-byte
    type costs nothing (the helper returns at once).  Nothing is emitted
    when the function sets check_alignment: false."""
    if func is None or not getattr(func, "check_alignment", True):
        return []
    names = set(p.name for p in buf_params)
    lines = []
    seen = set()
    for cp in cparams:
        if not cp.is_pointer or cp.base_type == "void":
            continue
        e = map_exprs.get(cp.name)
        if isinstance(e, Attr) and e.attr == "ptr" and isinstance(e.obj, Var) and e.obj.name in names:
            key = (e.obj.name, cp.base_type, "ptr")
            if key in seen:
                continue
            seen.add(key)
            where = '"' + _escape_c_str("{0}: arg '{1}'".format(func.name, e.obj.name)) + '"'
            lines.append(
                'if (c2py_check_alignment(info_{0}, sizeof({1}), "{1}", {2}) < 0)'.format(
                    e.obj.name, cp.base_type, where
                )
            )
            lines.append("    return NULL;")
        elif _is_plane_ptr_expr(e) and e.obj.obj.name in names:
            bname = e.obj.obj.name
            key = (bname, cp.base_type, "planes")
            if key in seen:
                continue
            seen.add(key)
            where = '"' + _escape_c_str("{0}: arg '{1}'".format(func.name, bname)) + '"'
            lines.append(
                'if (c2py_check_planes_alignment(pinfo_{0}, sizeof({1}), "{1}", {2}) < 0)'.format(
                    bname, cp.base_type, where
                )
            )
            lines.append("    return NULL;")
    return lines


def _implied_ndim_needs(ol, buf_params):
    """Sorted (buffer name, required ndim) pairs implied by shape[k]/strides[k]
    in the overload's map: expressions (k + 1 dimensions needed)."""
    names = set(p.name for p in buf_params)
    need = {}

    def walk(e):
        if isinstance(e, Subscript):
            o = e.obj
            if (
                isinstance(o, Attr)
                and o.attr in ("shape", "strides")
                and isinstance(o.obj, Var)
                and o.obj.name in names
                and e.index >= 0
            ):
                need[o.obj.name] = max(need.get(o.obj.name, 0), e.index + 1)
            walk(e.obj)
        elif isinstance(e, Attr):
            walk(e.obj)
        elif isinstance(e, (Compare, BinOp)):
            walk(e.left)
            walk(e.right)
        elif isinstance(e, UnaryOp):
            walk(e.operand)

    for e in ol.map_exprs.values():
        walk(e)
    return sorted(need.items())


def _implied_plane_needs(ol, func):
    """For a function with 'planes:', return (dense_bufs, plane_bufs) implied
    by ol.map_exprs: dense_bufs are plane-enabled buffer names mapped via
    .ptr (requiring pinfo_<b>->is_dense), and plane_bufs are (name, K) pairs
    mapped via .plane[k] (requiring pinfo_<b>->nplanes == K)."""
    planes = getattr(func, "planes", None) if func is not None else None
    if not planes:
        return [], []
    dense = set()
    plane = set()

    def walk(e):
        if isinstance(e, Subscript):
            if _is_plane_ptr_expr(e) and e.obj.obj.name in planes:
                plane.add(e.obj.obj.name)
                return
            walk(e.obj)
        elif isinstance(e, Attr):
            if e.attr == "ptr" and isinstance(e.obj, Var) and e.obj.name in planes:
                dense.add(e.obj.name)
                return
            walk(e.obj)
        elif isinstance(e, (Compare, BinOp)):
            walk(e.left)
            walk(e.right)
        elif isinstance(e, UnaryOp):
            walk(e.operand)

    for e in ol.map_exprs.values():
        walk(e)
    return sorted(dense), [(b, planes[b]) for b in sorted(plane)]


def _ol_cond(ol, buf_params, scalar_params, func=None):
    """Dispatch condition of an overload, or None if it always matches.

    An overload whose map: reads shape[k]/strides[k] of a buffer is only
    eligible when that buffer has more than k dimensions; the implied
    ndim terms come first so the user's when: never sees a short buffer.
    Plane-enabled buffers mapped as .ptr or .plane[k] get implied is_dense /
    nplanes == K terms.
    The element-type terms implied by the C pointee types follow (see
    _implied_format_checks), then the user's when:.
    """
    terms = ["info_{0}->ndim >= {1}".format(n, k) for n, k in _implied_ndim_needs(ol, buf_params)]
    dense_bufs, plane_bufs = _implied_plane_needs(ol, func)
    for b in dense_bufs:
        terms.append("pinfo_{0}->is_dense".format(b))
    for b, k in plane_bufs:
        terms.append("pinfo_{0}->nplanes == {1}".format(b, k))
    if func is not None:
        for src in _ol_format_terms(func, ol, buf_params):
            terms.append("(" + _expr_to_c(parse_expr(src), buf_params, scalar_params, ol) + ")")
    if ol.when_expr is not None:
        when_c = _expr_to_c(ol.when_expr, buf_params, scalar_params, ol)
        when_c = _when_cond(ol, when_c, scalar_params)
        if terms:
            when_c = "(" + when_c + ")"
        terms.append(when_c)
    if not terms:
        return None
    return " && ".join(terms)


def _emit_ndim_fallback(b, func_name, overloads, buf_params, func=None):
    """ValueError for a call no overload accepted because a buffer had too
    few dimensions for the shape[k]/strides[k] its map: reads, or the wrong
    element type for the C pointer it is passed as."""
    needs = {}
    for ol in overloads:
        for n, k in _implied_ndim_needs(ol, buf_params):
            needs[n] = min(needs.get(n, k), k)
    parts = ["'{0}' needs ndim >= {1}".format(n, needs[n]) for n in sorted(needs)]
    plane_req = {}
    for ol in overloads:
        dense_bufs, plane_bufs = _implied_plane_needs(ol, func)
        for n in dense_bufs:
            plane_req.setdefault(n, [])
            if "dense buffer" not in plane_req[n]:
                plane_req[n].append("dense buffer")
        for n, k in plane_bufs:
            plane_req.setdefault(n, [])
            lbl = "{0} planes".format(k)
            if lbl not in plane_req[n]:
                plane_req[n].append(lbl)
    for n in sorted(plane_req):
        parts.append("'{0}' needs {1}".format(n, " or ".join(plane_req[n])))
    fmts = {}
    if func is not None and not _func_level_format_checks(func, buf_params):
        for ol in overloads:
            for n, src in _implied_format_checks(func, ol, buf_params):
                fmts.setdefault(n, [])
                if src not in fmts[n]:
                    fmts[n].append(src)
    for n in sorted(fmts):
        parts.append("'{0}' needs {1}".format(n, " or ".join("(" + src + ")" for src in fmts[n])))
    parts = ", ".join(parts)
    # Report what each named buffer actually has, so the caller can see
    # which requirement failed.
    got_fmt = []
    got_args = []
    for n in sorted(set(needs) | set(fmts) | set(plane_req)):
        got_fmt.append("'{0}' format='%s' itemsize=\" C2PY_LLD \" ndim=%d".format(n))
        got_args.append('info_{0}->format ? info_{0}->format : "(null)"'.format(n))
        got_args.append("(long long)info_{0}->itemsize".format(n))
        got_args.append("(int)info_{0}->ndim".format(n))
    b.emit("        char _c2py_err[512];")
    b.emit(
        '        snprintf(_c2py_err, sizeof(_c2py_err), "{0}: no overload matches: {1} (got {2})", {3});'.format(
            _escape_c_str(func_name).replace("%", "%%"),
            _escape_c_str(parts).replace("%", "%%"),
            ", ".join(got_fmt),
            ", ".join(got_args),
        )
    )
    b.emit("        PyErr_SetString(PyExc_ValueError, _c2py_err);")
    b.emit("        return NULL;")


def _has_implied_ndim(overloads, buf_params, func=None):
    """True if some overload carries an implied ndim, plane, or element-type term."""
    if any(_implied_ndim_needs(ol, buf_params) for ol in overloads):
        return True
    if any(any(_implied_plane_needs(ol, func)) for ol in overloads):
        return True
    return func is not None and any(_ol_format_terms(func, ol, buf_params) for ol in overloads)


# Element check derived from the C pointee type of a parameter that is mapped
# to exactly "<buf>.ptr" (B1).  Keys are the base_type spellings parser.py
# accepts (see _C_TYPES_INT); the values are ordinary check expressions, so
# they go through the same format matcher (_expr_to_c, c2py_format_type) as
# user-written ones.  'l'/'L' are platform-sized: _expr_to_c already adds
# itemsize == sizeof(long), and the itemsize term here picks the row whose
# width matches (so 'l' is int32 where sizeof(long) == 4, int64 where it is
# 8).  The itemsize term is ANDed outside the 'or' so that gcc does not see
# itemsize == sizeof(long) && itemsize == 4 as a constant contradiction.
# void gets no check; other pointee types (intptr_t, ptrdiff_t, size_t,
# _Bool) get none either and a generation-time warning.
# Ordered: _pointee_types_for() quotes these names in error messages, and a
# dict has no defined order before Python 3.7 (generated C must not depend
# on the interpreter that ran the generator).
_POINTEE_FORMAT_TABLE = (
    ("double", "{0}.format == 'd'"),
    ("float", "{0}.format == 'f'"),
    ("int8_t", "{0}.format == 'b'"),
    ("uint8_t", "{0}.format == 'B'"),
    ("char", "{0}.itemsize == 1"),
    ("int16_t", "{0}.format == 'h'"),
    ("uint16_t", "{0}.format == 'H'"),
    ("int32_t", "({0}.format == 'i' or {0}.format == 'l') and {0}.itemsize == 4"),
    ("int", "({0}.format == 'i' or {0}.format == 'l') and {0}.itemsize == 4"),
    ("uint32_t", "({0}.format == 'I' or {0}.format == 'L') and {0}.itemsize == 4"),
    ("int64_t", "({0}.format == 'q' or {0}.format == 'l') and {0}.itemsize == 8"),
    ("uint64_t", "({0}.format == 'Q' or {0}.format == 'L') and {0}.itemsize == 8"),
)
_POINTEE_FORMAT_CHECK = dict(_POINTEE_FORMAT_TABLE)


def _pointee_types_for(buf_name, src):
    """C pointee types whose derived check for buf_name is src, in table
    order (int32_t and int share one check)."""
    return [t for t, tpl in _POINTEE_FORMAT_TABLE if _expr_to_source(parse_expr(tpl.format(buf_name))) == src]


def _mentions_elem_type(expr, buf_name):
    """True if expr reads <buf_name>.format or <buf_name>.itemsize."""
    if expr is None:
        return False
    if isinstance(expr, Attr):
        if expr.attr in ("format", "itemsize") and isinstance(expr.obj, Var) and expr.obj.name == buf_name:
            return True
        return _mentions_elem_type(expr.obj, buf_name)
    if isinstance(expr, Subscript):
        return _mentions_elem_type(expr.obj, buf_name)
    if isinstance(expr, (Compare, BinOp)):
        return _mentions_elem_type(expr.left, buf_name) or _mentions_elem_type(expr.right, buf_name)
    if isinstance(expr, UnaryOp):
        return _mentions_elem_type(expr.operand, buf_name)
    return False


def _pointee_checks(cparams, map_exprs, buf_name, label, warnings):
    """Sorted check sources implied by the pointer params in cparams that are
    mapped to exactly <buf_name>.ptr or <buf_name>.plane[k]; unknown pointee
    types are reported in `warnings` (when it is a list)."""
    srcs = set()
    for cp in cparams:
        if not cp.is_pointer:
            continue
        e = map_exprs.get(cp.name)
        is_buf_ptr = isinstance(e, Attr) and e.attr == "ptr" and isinstance(e.obj, Var) and e.obj.name == buf_name
        if not (is_buf_ptr or _is_plane_ptr_expr(e, buf_name)):
            continue
        if cp.base_type == "void":
            continue
        src = _POINTEE_FORMAT_CHECK.get(cp.base_type)
        if src is None:
            if warnings is not None:
                warnings.append(
                    "{0}: parameter '{1}' ({2} *) has no derived element-type check for buffer '{3}'".format(
                        label, cp.name, cp.base_type, buf_name
                    )
                )
            continue
        srcs.add(src.format(buf_name))
    return sorted(srcs)


def _implied_format_checks(func, ol, buf_params, warnings=None):
    """(buffer name, check source) pairs implied for overload ol by the C
    pointee types of params mapped to exactly <buf>.ptr.  Nothing is implied
    for a buffer whose format or itemsize the function's checks: or ol's
    when: (group or variant level) already read, or when the function sets
    check_format: false.  A grouped overload gets a term only if every
    variant implies the same one."""
    if not getattr(func, "check_format", True):
        return []
    whens = [ol.when_expr]
    if ol.variants:
        whens.extend(v.when_expr for v in ol.variants)
    out = []
    for p in buf_params:
        b = p.name
        if any(_mentions_elem_type(c, b) for c in func.checks) or any(_mentions_elem_type(w, b) for w in whens):
            continue
        if ol.variants:
            per_variant = [
                _pointee_checks(v.params, ol.map_exprs, b, "{0}/{1}".format(func.name, v.name), warnings)
                for v in ol.variants
            ]
            implied = per_variant[0]
            if any(s != implied for s in per_variant[1:]):
                if warnings is not None:
                    warnings.append(
                        "{0}: variants of group '{1}' take different element types from buffer '{2}'; "
                        "no derived element-type check (constrain {2}.format in when:)".format(
                            func.name, ol.group_name or "?", b
                        )
                    )
                continue
        else:
            implied = _pointee_checks(ol.params, ol.map_exprs, b, func.name, warnings)
        for src in implied:
            out.append((b, src))
    return out


def _func_level_format_checks(func, buf_params):
    """Derived checks emitted as function-level checks: only for a single
    flat unconditional overload (normal 'check failed' message).  With
    several overloads they are ANDed into each overload's condition."""
    ols = func.overloads
    if len(ols) == 1 and ols[0].variants is None and ols[0].when_expr is None:
        return [(b, parse_expr(src)) for b, src in _implied_format_checks(func, ols[0], buf_params)]
    return []


def _ol_format_terms(func, ol, buf_params):
    if _func_level_format_checks(func, buf_params):
        return []
    return [src for _b, src in _implied_format_checks(func, ol, buf_params)]


def _warn_unchecked_pointees(func, buf_params):
    """Print (once per function) the pointer params that get no derived
    element-type check because their pointee type is not in the table."""
    warnings = []
    for ol in func.overloads:
        _implied_format_checks(func, ol, buf_params, warnings)
    seen = set()
    for w in warnings:
        if w not in seen:
            seen.add(w)
            sys.stderr.write("c2py23: warning: " + w + "\n")


class CBuilder:
    """Stateful builder for generating C wrapper code.

    Tracks buffer acquires, GIL depth, and output-object construction so
    that cleanup code is always structurally correct.
    """

    def __init__(self):
        self.lines = []
        self._buf_names = []  # declared buffer names in order
        self._acq_names = set()  # declared acq flag names
        self._acquired = []  # buffers acquired (stack, in order)
        self._acq_order = []  # backend source order (C2PY_PIN_* values)
        self._gil_depth = 0
        self._in_wrapper = False
        self._in_cleanup = False
        self._impl_has_gil_release = False
        self._gil_restore_before_py = True  # invariant marker
        self._has_goto_cleanup = False
        self._planes_map = {}  # buf_var -> K for plane-enabled buffers

    # -- Low-level emit --

    def emit(self, line=""):
        self.lines.append(line)

    def emit_indent(self, indent, line=""):
        self.lines.append(indent + line)

    def emit_blank(self):
        self.lines.append("")

    def get_code(self):
        return "\n".join(self.lines) + "\n"

    def extend(self, other):
        """Merge another CBuilder's output into this one."""
        self.lines.extend(other.lines)

    # -- Buffer management in wrapper --

    def declare_buffer(self, name, planes_k=0):
        self._buf_names.append(name)
        base = name.replace("info_", "", 1)
        if planes_k > 0:
            self._planes_map[name] = planes_k
            self.emit("    c2py_buf_pin pin_{0}[{1}];".format(base, planes_k))
            self.emit("    c2py_planes_info pinfo_{0};".format(base))
            self.emit("    void *_planes_{0}[{1}];".format(base, planes_k))
        else:
            self.emit("    c2py_buf_pin pin_{0};".format(base))
            self.emit("    c2py_ptr_info info_{0};".format(base))

    def emit_buf_pin_init(self, buf_var):
        base = buf_var.replace("info_", "", 1)
        if buf_var in self._planes_map:
            self.emit("    c2py_planes_pin_init(pin_{0}, {1});".format(base, self._planes_map[buf_var]))
        else:
            self.emit("    c2py_pin_init(&pin_{0});".format(base))

    def acquire_buffer(self, buf_var, py_var, flags, func_name):
        """Emits c2py_pin / c2py_pin_planes with correct failure path.

        First buffer: return NULL on failure (nothing to clean up).
        Subsequent: goto cleanup on failure.
        """
        first = len(self._acquired) == 0
        base = buf_var.replace("info_", "", 1)
        if buf_var in self._planes_map:
            k = self._planes_map[buf_var]
            where = '"' + _escape_c_str("{0}: arg '{1}'".format(func_name, base)) + '"'
            self.emit(
                "    if (c2py_pin_planes({0}, pin_{1}, &pinfo_{1}, _planes_{1}, {2}, {3}, _acqord_{4}, {5}, {6}) == -1)".format(
                    py_var, base, k, flags, func_name, len(self._acq_order), where
                )
            )
        else:
            self.emit(
                "    if (c2py_pin({0}, &pin_{1}, &info_{1}, {2}, _acqord_{3}, {4}) == -1)".format(
                    py_var, base, flags, func_name, len(self._acq_order)
                )
            )
        if first:
            self.emit("        return NULL;")
        else:
            self.emit("        goto cleanup;")
            self._has_goto_cleanup = True
        self._acquired.append(buf_var)

    def enter_cleanup(self):
        self._in_cleanup = True
        if not self._acquired:
            return
        if self._has_goto_cleanup:
            self.emit("cleanup:")
        for buf_var in reversed(self._acquired):
            base = buf_var.replace("info_", "", 1)
            if buf_var in self._planes_map:
                self.emit("    c2py_planes_unpin(pin_{0}, {1});".format(base, self._planes_map[buf_var]))
            else:
                self.emit("    c2py_unpin_buffer(&pin_{0});".format(base))
        self._acquired = []
        self._has_goto_cleanup = False

    def _acq_name(self, buf_var):
        base = buf_var.replace("info_", "", 1)
        return "pin_{0}.acquired".format(base)

    # -- GIL management --

    def gil_save(self, cond_var, thread_state_var, indent="    "):
        self._gil_depth += 1
        self.emit(indent + "if ({0}) {1} = PyEval_SaveThread();".format(cond_var, thread_state_var))

    def gil_restore(self, cond_var, thread_state_var, indent="    "):
        if self._gil_depth <= 0:
            raise ValueError("gil_restore without matching gil_save")
        self._gil_depth -= 1
        self.emit(indent + "if ({0}) PyEval_RestoreThread({1});".format(cond_var, thread_state_var))

    def assert_gil_balanced(self, name):
        if self._gil_depth != 0:
            raise ValueError("Function '%s': unbalanced GIL save/restore (%d)" % (name, self._gil_depth))

    # -- Output scalar construction --

    def _check_output_obj(self, obj_var, indent="    "):
        """Emit NULL check + Py_DECREF cleanup for an output object."""
        self.emit(indent + "if ({0} == NULL) {{".format(obj_var))
        self.emit(indent + "    Py_DECREF(_c2py_tup);")
        self.emit(indent + "    return NULL;")
        self.emit(indent + "}")

    def emit_tuple_new(self, n, indent="    "):
        self.emit(indent + "_c2py_tup = PyTuple_New({0});".format(n))
        self.emit(indent + "if (_c2py_tup == NULL) return NULL;")

    def emit_output(self, index, val, ctype, indent="    "):
        self.emit(indent + "_c2py_obj{0} = {1};".format(index, _OUTPUT_FROM_C[ctype].format(val)))
        self._check_output_obj("_c2py_obj{0}".format(index), indent)
        self.emit(indent + "PyTuple_SetItem(_c2py_tup, {0}, _c2py_obj{0});".format(index))

    # -- Restrict and contiguity checks --

    def emit_restrict_checks(self, buf_params, func):
        """Emit restrict alias checks between writable buffers."""
        writable = set()
        const_set = set()
        for p in buf_params:
            for ol in func.overloads:
                if ol.variants:
                    all_params = []
                    for v in ol.variants:
                        all_params.extend(v.params)
                    for cp in all_params:
                        if cp.is_pointer:
                            expr = ol.map_exprs.get(cp.name)
                            if expr is not None and _expr_refers_to(expr, p.name):
                                if cp.is_const:
                                    const_set.add(p.name)
                                else:
                                    writable.add(p.name)
                else:
                    for cp in ol.params:
                        if cp.is_pointer:
                            expr = ol.map_exprs.get(cp.name)
                            if expr is not None and _expr_refers_to(expr, p.name):
                                if cp.is_const:
                                    const_set.add(p.name)
                                else:
                                    writable.add(p.name)

        # Order buffers writables-first so the runtime helper can treat the
        # first n_writable entries as the writable set and check each
        # against every buffer (including read-only ones).  A buffer that is
        # writable in any overload counts as writable.
        ordered_writable = sorted(writable)
        if not ordered_writable:
            return
        ordered = ordered_writable + sorted(n for n in const_set if n not in writable)
        planes = getattr(func, "planes", None) or {}

        if not planes:
            infos = ", ".join("&info_" + n for n in ordered)
            self.emit("    /* restrict check: writable buffers must not overlap */")
            self.emit("    {")
            self.emit("        c2py_ptr_info *_c2py_ov[] = {{ {0} }};".format(infos))
            self.emit(
                "        if (c2py_check_no_overlap(_c2py_ov, {0}, {1}) < 0)".format(len(ordered_writable), len(ordered))
            )
            self.emit("            goto cleanup;")
            self.emit("    }")
            self.emit("")
            self._has_goto_cleanup = True
        else:
            max_ranges = sum(planes.get(n, 1) for n in ordered)
            self.emit("    /* restrict check: writable buffers/planes must not overlap */")
            self.emit("    {")
            self.emit("        c2py_byte_range _c2py_ov[{0}];".format(max_ranges))
            self.emit("        int _c2py_nr = 0;")
            self.emit("        int _c2py_nw = 0;")
            for n in ordered_writable:
                if n in planes:
                    self.emit("        _c2py_nr += c2py_planes_add_ranges(&pinfo_{0}, &_c2py_ov[_c2py_nr]);".format(n))
                else:
                    self.emit("        _c2py_ov[_c2py_nr].start = (uintptr_t)info_{0}.ptr;".format(n))
                    self.emit("        _c2py_ov[_c2py_nr].len = info_{0}.len;".format(n))
                    self.emit("        _c2py_nr++;")
            self.emit("        _c2py_nw = _c2py_nr;")
            for n in ordered:
                if n in ordered_writable:
                    continue
                if n in planes:
                    self.emit("        _c2py_nr += c2py_planes_add_ranges(&pinfo_{0}, &_c2py_ov[_c2py_nr]);".format(n))
                else:
                    self.emit("        _c2py_ov[_c2py_nr].start = (uintptr_t)info_{0}.ptr;".format(n))
                    self.emit("        _c2py_ov[_c2py_nr].len = info_{0}.len;".format(n))
                    self.emit("        _c2py_nr++;")
            self.emit("        if (c2py_check_no_overlap_ranges(_c2py_ov, _c2py_nw, _c2py_nr) < 0)")
            self.emit("            goto cleanup;")
            self.emit("    }")
            self.emit("")
            self._has_goto_cleanup = True

    def emit_contiguity_decls(self, buf_params, planes=None):
        """Declare the per-buffer axis variables (C89: before any statement)."""
        planes = planes or {}
        for p in buf_params:
            if p.name in planes:
                self.emit("    c2py_ptr_info *info_{0} = &pinfo_{0}->base;".format(p.name))
                self.emit("    int _c2py_slow_axis_info_{0} = pinfo_{0}->slow_axis;".format(p.name))
                self.emit("    int _c2py_fast_axis_info_{0} = pinfo_{0}->fast_axis;".format(p.name))
            else:
                self.emit("    int _c2py_slow_axis_info_{0} = -1;".format(p.name))
                self.emit("    int _c2py_fast_axis_info_{0} = -1;".format(p.name))

    def emit_contiguity_checks(self, buf_params, func_name, planes=None):
        """Emit contiguity validation for each buffer.

        Also emits _c2py_slow_axis_buf_{name} -- the index of the slowest
        varying axis (0 for C-contiguous, ndim-1 for F-contiguous).
        Set to -1 if the buffer is not C or F contiguous (rejected anyway).
        Alignment is checked per overload, see _align_lines().
        """
        if not buf_params:
            return
        planes = planes or {}

        for p in buf_params:
            name = p.name
            if name in planes:
                self.emit("    (void)info_{0};".format(name))
                self.emit("    (void)_c2py_slow_axis_info_{0};".format(name))
                self.emit("    (void)_c2py_fast_axis_info_{0};".format(name))
                continue
            self.emit("    (void)_c2py_slow_axis_info_{0};".format(name))
            self.emit("    (void)_c2py_fast_axis_info_{0};".format(name))
            self.emit("    /* contiguity check: {0} */".format(name))
            # info_<name> is already a c2py_ptr_info* inside the impl.
            where = '"' + _escape_c_str("{0}: arg '{1}'".format(func_name, name)) + '"'
            self.emit(
                "    if (c2py_check_contiguity(info_{0}, &_c2py_slow_axis_info_{0}, "
                "&_c2py_fast_axis_info_{0}, {1}) < 0)".format(name, where)
            )
            self.emit("        return NULL;")
            self.emit("")


# ---------------------------------------------------------------------------
# Module-level helper
# ---------------------------------------------------------------------------


def _make_decl_string(ret, name, params):
    """Build extern declaration, handling array-typed parameters."""

    def _dim(d):
        """Format one array dimension: None -> [] , otherwise -> [N]."""
        return "[]" if d is None else "[%s]" % d

    parts = []
    for p in params:
        if p.array_dims:
            base = ("const " if p.is_const else "") + p.base_type
            if len(p.array_dims) == 1:
                # single-dim array parameter; keep restrict on the pointer
                # (MSVC accepts *restrict but rejects [restrict])
                if p.restrict:
                    parts.append("%s *restrict %s" % (base, p.name))
                else:
                    parts.append("%s %s%s" % (base, p.name, _dim(p.array_dims[0])))
            else:
                inner = "".join(_dim(d) for d in p.array_dims[1:])
                if p.restrict:
                    parts.append("%s (*restrict %s)%s" % (base, p.name, inner))
                else:
                    parts.append("%s (*%s)%s" % (base, p.name, inner))
        else:
            parts.append(p.ctype + " " + p.name)
    return "extern {} {}({});".format(ret if ret != "void" else "void", name, ", ".join(parts))


# ---------------------------------------------------------------------------
# Top-level generate function (CBuilder version)
# ---------------------------------------------------------------------------


def generate(module_def, use_single_header=False):
    """Generate C wrapper source for a module using CBuilder pattern.

    Args:
        module_def: Parsed ModuleDef AST.
        use_single_header: If True, emit #define C2PY_IMPLEMENTATION +
            #include "c2py.h" instead of #include "c2py_runtime.h".

    Returns C source string.
    """
    b = CBuilder()

    # Header
    b.emit("/* Generated by c2py23 v{0} - do not edit by hand */".format(__version__))
    b.emit("#include <stdio.h>")
    if use_single_header:
        b.emit("#define C2PY_IMPLEMENTATION")
        b.emit('#include "c2py.h"')
    else:
        b.emit('#include "c2py_runtime.h"')
    for h in module_def.headers:
        b.emit('#include "{0}"'.format(h))
    b.emit_blank()

    has_gil_release = any(f.gil_release for f in module_def.functions)
    has_free_threading = module_def.free_threading

    seen = set()
    for func in module_def.functions:
        for ol in func.overloads:
            if ol.variants:
                for v in ol.variants:
                    cn = v.c_name
                    if cn is None:
                        cn = v.sig_str.split("(")[0].strip().split()[-1]
                    if cn not in seen:
                        seen.add(cn)
                        b.emit(_make_decl_string(v.return_type, cn, v.params))
            else:
                cn = ol.c_name
                if cn is None:
                    cn = ol.sig_str.split("(")[0].strip().split()[-1]
                if cn not in seen:
                    seen.add(cn)
                    b.emit(_make_decl_string(ol.return_type, cn, ol.params))
    b.emit_blank()

    # Timing declarations
    if module_def.timing:
        _emit_timing_decls(b, module_def)

    # GIL release declarations
    if has_gil_release:
        b.emit("/* ---- GIL release ---- */")
        b.emit("static int _c2py_gil_release_enabled = 1;")
        for func in module_def.functions:
            if func.gil_release:
                b.emit("static int _gil_release_{0} = 1;".format(func.name))
        b.emit_blank()

    # Per-function emission (each function gets its own CBuilder to
    # prevent state leaks -- _has_goto_cleanup, _acquired, _gil_depth
    # all start fresh for each function).
    for func in module_def.functions:
        fb = CBuilder()
        _emit_function(fb, func, module_def.name, module_def.timing, has_gil_release)
        b.extend(fb)

    # Module init
    _emit_module_init(b, module_def, has_free_threading, has_gil_release)

    code = b.get_code()
    verify_c_invariants(code)
    return code


# ---------------------------------------------------------------------------
# Function-level emission (CBuilder pattern)
# ---------------------------------------------------------------------------


def _emit_function(b, func, module_name, timing, has_gil_release):
    name = func.name
    buf_params = [p for p in func.py_params if p.pytype == "buffer"]
    scalar_params = [p for p in func.py_params if p.pytype != "buffer"]

    # Acquisition backend order from .c2py `acquire:` key (default: [ndarray, buffer])
    acq = getattr(func, "acquire", None) or ["C2PY_PIN_NDARRAY", "C2PY_PIN_PEP3118"]
    b._acq_order = acq
    if buf_params:
        vals = ", ".join(acq)
        b.emit("static const uint8_t _acqord_{0}[] = {{ {1} }};".format(name, vals))
        b.emit_blank()

    b.emit("/* " + "-" * 44 + " */")
    b.emit("/* Wrapper for: {0} */".format(name))
    b.emit("/* " + "-" * 44 + " */")
    b.emit_blank()

    _warn_unchecked_pointees(func, buf_params)

    has_groups = any(ol.variants for ol in func.overloads)
    if has_groups:
        _emit_static_dispatch(b, func, buf_params, scalar_params, timing)

    _emit_impl_func(b, func, buf_params, scalar_params, timing, has_gil_release)

    # Wrapper functions (VARARGS + FASTCALL)
    # FASTCALL first: the VARARGS shim forwards to it, so it must be
    # declared before use (both are static functions).
    _emit_fastcall_wrapper(b, func, buf_params, scalar_params, timing)
    _emit_varargs_wrapper(b, func, buf_params, scalar_params, timing)

    b.assert_gil_balanced(name)


# ---------------------------------------------------------------------------
# Static dispatch (grouped overloads)
# ---------------------------------------------------------------------------


def _emit_static_dispatch(b, func, buf_params, scalar_params, timing):
    name = func.name
    groups = [(i, ol) for i, ol in enumerate(func.overloads) if ol.variants]

    b.emit("/* ---- Variant dispatch for {0} ---- */".format(name))
    b.emit_blank()

    def _perf_meta(gi, vi, v):
        """Emit perf struct metadata for a variant."""
        if not timing:
            return
        c_name = v.c_name or v.sig_str.split("(")[0].strip().split()[-1]
        pf = "_perf_{0}__{1}".format(name, c_name)
        b.emit("        {0}.variant = {1};".format(pf, vi))
        b.emit("        {0}.group_idx = {1};".format(pf, gi))
        b.emit('        {0}.variant_name = "{1}";'.format(pf, v.name))
        b.emit("        _active_perf_{0} = &{1};".format(name, pf))

    for gi, (i, ol) in enumerate(groups):
        b.emit("static int _var_{0}_{1} = -1;".format(name, gi))
        b.emit("static const char *_vname_{0}_{1} = NULL;".format(name, gi))

    b.emit_blank()

    for gi, (i, ol) in enumerate(groups):
        b.emit("static void _resolve_{0}_{1}(void) {{".format(name, gi))
        for vi, v in enumerate(ol.variants):
            if not v.default:
                continue
            if v.when_expr is not None:
                when_c = _expr_to_c(v.when_expr, buf_params, scalar_params, None)
                b.emit("    if ({0}) {{".format(when_c))
                b.emit('        _var_{0}_{1} = {2}; _vname_{0}_{1} = "{3}";'.format(name, gi, vi, v.name))
                _perf_meta(gi, vi, v)
                b.emit("        return;")
                b.emit("    }")
        # The auto-resolve fallback (used when no when:-guarded variant
        # matches) is the unconditional (when-less) default:true variant.
        # parser.py already validates that there is exactly one such
        # candidate per group for specs loaded via load_c2py()/
        # from_c2py_dict(); re-checked here defensively in case a
        # ModuleDef was built programmatically without going through it.
        group_label = ol.group_name or "group{}".format(gi)
        if not any(v.default for v in ol.variants):
            raise ValueError(
                "Group '{0}' has no variant with default: true. "
                "At least one variant must be auto-selectable.".format(group_label)
            )
        unconditional = [vi for vi, v in enumerate(ol.variants) if v.default and v.when_expr is None]
        if not unconditional:
            raise ValueError(
                "Group '{0}' has no unconditional variant -- every default: true variant "
                "has a when: condition, so there is no safe fallback if none of them match "
                "at runtime. Add one plain variant with no when: condition.".format(group_label)
            )
        if len(unconditional) == 1:
            fallback_vi = unconditional[0]
        else:
            marked = [vi for vi in unconditional if ol.variants[vi].fallback]
            if len(marked) != 1:
                names = ", ".join(ol.variants[vi].name for vi in unconditional)
                raise ValueError(
                    "Group '{0}' has {1} unconditional variants eligible as the auto-resolve "
                    "fallback ({2}). Mark exactly one with 'fallback': True.".format(
                        group_label, len(unconditional), names
                    )
                )
            fallback_vi = marked[0]
        b.emit(
            '    _var_{0}_{1} = {2}; _vname_{0}_{1} = "{3}";'.format(
                name, gi, fallback_vi, ol.variants[fallback_vi].name
            )
        )
        _perf_meta(gi, fallback_vi, ol.variants[fallback_vi])
        b.emit("}")
        b.emit_blank()

    # Aggregate resolve
    b.emit("static void _resolve_{0}(void) {{".format(name))
    for gi in range(len(groups)):
        b.emit("    _resolve_{0}_{1}();".format(name, gi))
    b.emit("}")
    b.emit_blank()

    # Rebind function
    b.emit("static PyObject* _rebind_{0}(PyObject *self, PyObject *args) {{".format(name))
    b.emit("    const char *target = NULL;")
    b.emit('    if (!C2PY.ParseTuple(args, "z", &target)) return NULL;')
    b.emit_blank()
    b.emit("    if (target == NULL) {")
    b.emit("        _resolve_{0}();".format(name))
    b.emit("        Py_RETURN_NONE;")
    b.emit("    }")
    b.emit_blank()
    for gi, (i, ol) in enumerate(groups):
        for vi, v in enumerate(ol.variants):
            b.emit('    if (!strcmp(target, "{0}")) {{'.format(v.name))
            b.emit('        _var_{0}_{1} = {2}; _vname_{0}_{1} = "{3}";'.format(name, gi, vi, v.name))
            _perf_meta(gi, vi, v)
            b.emit("        Py_RETURN_NONE;")
            b.emit("    }")
    b.emit_blank()
    b.emit('    C2PY.Err_SetString(C2PY.exc_ValueError, "unknown variant");')
    b.emit("    return NULL;")
    b.emit("}")
    b.emit_blank()

    # Variants enumeration function
    b.emit("static PyObject* _variants_{0}(PyObject *self, PyObject *args) {{".format(name))
    # Collect all variant names across groups
    all_names = []
    for gi, (i, ol) in enumerate(groups):
        for v in ol.variants:
            all_names.append(v.name)
    b.emit("    PyObject *tuple = PyTuple_New({0});".format(len(all_names)))
    b.emit("    if (tuple == NULL) return NULL;")
    for idx, vname in enumerate(all_names):
        b.emit(
            '        PyTuple_SetItem(tuple, {0}, PyBytes_FromStringAndSize("{1}", {2}));'.format(idx, vname, len(vname))
        )
    b.emit("    return tuple;")
    b.emit("}")
    b.emit_blank()


# ---------------------------------------------------------------------------
# Impl function
# ---------------------------------------------------------------------------


def _emit_impl_func(b, func, buf_params, scalar_params, timing, has_gil_release):
    name = func.name
    void_ptr_names = _collect_void_ptr_names(func)
    planes = getattr(func, "planes", None) or {}

    params_c = []
    for p in buf_params:
        if p.name in planes:
            params_c.append("c2py_planes_info *pinfo_" + p.name)
        else:
            params_c.append("c2py_ptr_info *info_" + p.name)
    for p in scalar_params:
        if p.pytype == "int":
            if p.name in void_ptr_names:
                params_c.append("intptr_t c_{0}".format(p.name))
            else:
                params_c.append("long long c_{0}".format(p.name))
        else:
            params_c.append("double c_{0}".format(p.name))

    b.emit("static PyObject*")
    b.emit("_{0}_impl({1})".format(name, ", ".join(params_c)))
    b.emit("{")

    # C89: every declaration precedes the first statement.
    b.emit_contiguity_decls(buf_params, planes)
    if _func_uses_checked_arith(func, scalar_params):
        b.emit("    int _c2py_ovf = 0;  /* set by c2py_*_ll on overflow */")

    if timing:
        b.emit("    int _c2py_do_time = _c2py_timing_enabled;")
        b.emit("    uint64_t _c2py_ct0 = 0, _c2py_ct1 = 0;")
        b.emit_blank()

    gil = func.gil_release and has_gil_release
    if gil:
        b.emit("    int _c2py_do_gil = _c2py_gil_release_enabled" " && _gil_release_{0};".format(name))
        b.emit("    void *_c2py_thread_state = NULL;")
        b.emit_blank()

    # Contiguity checks (inside impl so when: conditions can use them)
    b.emit_contiguity_checks(buf_params, name, planes)

    # Checks
    for check in func.checks:
        b.emit("    /* check: {0} */".format(_expr_to_source(check)))
        _emit_check(b, check, buf_params, scalar_params, name)
    for buf, check in _func_level_format_checks(func, buf_params):
        _emit_derived_check(b, buf, check, buf_params, scalar_params, name)

    # Overload dispatch
    _emit_overload_dispatch(b, func, buf_params, scalar_params, timing, has_gil_release)

    b.emit_blank()
    b.emit("#ifdef _MSC_VER")
    b.emit("__pragma(warning(push))")
    b.emit("__pragma(warning(disable:4702)) /* unreachable code */")
    b.emit("#endif")
    b.emit("    return NULL;")
    b.emit("#ifdef _MSC_VER")
    b.emit("__pragma(warning(pop))")
    b.emit("#endif")
    b.emit("}")
    b.emit_blank()


# ---------------------------------------------------------------------------
# Check emission
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Overload dispatch emission
# ---------------------------------------------------------------------------


def _emit_overload_dispatch(b, func, buf_params, scalar_params, timing, has_gil_release):
    name = func.name
    overloads = func.overloads
    default_raise = func.default_raise
    gil = func.gil_release and has_gil_release

    has_groups = any(ol.variants for ol in overloads)
    if not has_groups:
        _emit_flat_dispatch(b, overloads, buf_params, scalar_params, timing, name, gil, default_raise, func)
        return

    group_index = 0
    for i, ol in enumerate(overloads):
        is_group = ol.variants is not None
        cond = _ol_cond(ol, buf_params, scalar_params, func)
        if i == 0:
            if cond is not None:
                b.emit("    if (" + cond + ") {")
            else:
                b.emit("    if (1) {  /* group 0 (always) */")
        else:
            if cond is not None:
                b.emit("    } else if (" + cond + ") {")
            else:
                b.emit("    }} else {{  /* group {0} (always) */".format(i))

        if is_group:
            gi = group_index
            for line in _when_ovf_lines(ol, scalar_params, name):
                b.emit("        " + line)
            b.emit("        /* group {0}: {1} variants */".format(gi, len(ol.variants)))
            b.emit("        switch (_var_{0}_{1}) {{".format(name, gi))

            for vi, v in enumerate(ol.variants):
                syn_ol = COverload(
                    v.sig_str,
                    v.params,
                    v.return_type,
                    ol.map_exprs,
                    v.when_expr,
                    name=v.name,
                    outputs=v.outputs,
                    c_name=v.c_name,
                )
                b.emit("        case {0}: {{".format(vi))
                _emit_c_call(
                    b,
                    syn_ol,
                    buf_params,
                    scalar_params,
                    timing,
                    name,
                    gil,
                    indent="                ",
                    pre_lines=_align_lines(func, v.params, ol.map_exprs, buf_params),
                )
                b.emit("            break;")
                b.emit("        }")
            b.emit("        default: break;")
            b.emit("        }")
            group_index += 1
        else:
            b.emit("        /* {0} */".format(ol.sig_str))
            _emit_c_call(
                b,
                ol,
                buf_params,
                scalar_params,
                timing,
                name,
                gil,
                indent="        ",
                pre_lines=_when_ovf_lines(ol, scalar_params, name)
                + _align_lines(func, ol.params, ol.map_exprs, buf_params),
            )

    if default_raise:
        b.emit("    } else {")
        _emit_default_raise_body(b, default_raise, buf_params)
    elif _has_implied_ndim(overloads, buf_params, func):
        b.emit("    } else {")
        _emit_ndim_fallback(b, name, overloads, buf_params, func)
    b.emit("    }")


# ---------------------------------------------------------------------------
# Flat dispatch emission
# ---------------------------------------------------------------------------


def _emit_flat_dispatch(b, overloads, buf_params, scalar_params, timing, name, gil, default_raise, func=None):
    if len(overloads) == 1 and _ol_cond(overloads[0], buf_params, scalar_params, func) is None:
        b.emit("    /* overload 0 (always) */")
        b.emit("    {")
        _emit_c_call(
            b,
            overloads[0],
            buf_params,
            scalar_params,
            timing,
            name,
            gil,
            pre_lines=_align_lines(func, overloads[0].params, overloads[0].map_exprs, buf_params),
        )
        b.emit("    }")
        return

    for i, ol in enumerate(overloads):
        cond = _ol_cond(ol, buf_params, scalar_params, func)
        if i == 0:
            if cond is not None:
                b.emit("    if (" + cond + ") {")
            else:
                b.emit("    if (1) {  /* overload 0 (always) */")
        else:
            if cond is not None:
                b.emit("    } else if (" + cond + ") {")
            else:
                b.emit("    }} else {{  /* overload {0} (always) */".format(i))
        b.emit("        /* {0} */".format(ol.sig_str))
        _emit_c_call(
            b,
            ol,
            buf_params,
            scalar_params,
            timing,
            name,
            gil,
            pre_lines=_when_ovf_lines(ol, scalar_params, name)
            + _align_lines(func, ol.params, ol.map_exprs, buf_params),
        )

    if default_raise:
        b.emit("    } else {")
        _emit_default_raise_body(b, default_raise, buf_params)
    elif _has_implied_ndim(overloads, buf_params, func):
        b.emit("    } else {")
        _emit_ndim_fallback(b, name, overloads, buf_params, func)
    b.emit("    }")


# ---------------------------------------------------------------------------
# C call emission
# ---------------------------------------------------------------------------


def _emit_c_call(
    b,
    ol,
    buf_params,
    scalar_params,
    timing,
    func_name,
    gil_release_call=False,
    indent=None,
    pre_lines=(),
):
    """Emit one C call.  pre_lines run after the output declarations (C89)."""
    if indent is None:
        indent = "        "

    def emitl(line):
        b.emit_indent(indent, line)

    c_name = ol.c_name
    if c_name is None:
        c_name = ol.sig_str.split("(")[0].strip().split()[-1]
    perf_name = "_perf_{0}__{1}".format(func_name, c_name)
    outputs = getattr(ol, "outputs", {}) or {}

    # Declare output variables before call
    for p in ol.params:
        if p.name in outputs:
            ctype = outputs[p.name]
            var_name = "_out_{0}".format(p.name)
            # Declare with the exact C type the callee writes through.
            if ctype not in _OUTPUT_FROM_C:
                raise ValueError("unsupported output type '{0}' for param '{1}'".format(ctype, p.name))
            emitl("{0} {1} = 0;".format(ctype, var_name))
    for line in pre_lines:
        emitl(line)

    # Build args
    args = []
    for p in ol.params:
        if p.name in outputs:
            args.append("&_out_{0}".format(p.name))
            continue
        expr = ol.map_exprs.get(p.name)
        if expr is None:
            continue
        arg_c = _expr_to_c(expr, buf_params, scalar_params, ol)
        # Add casts for void* / type conversion.  raw_c keeps the pre-cast
        # value for the range check below.
        raw_c = arg_c
        if p.is_pointer and _is_ptr_expr(expr):
            raw_c = "(" + p.ctype + ")" + raw_c
            arg_c = raw_c
        elif p.is_pointer and p.base_type == "void":
            raw_c = "(void *)(intptr_t)" + raw_c
            arg_c = raw_c
        elif not p.is_pointer and p.base_type not in ("double", "void"):
            arg_c = "(" + p.ctype + ")(" + arg_c + ")"
        # Evaluate checked arithmetic once up front so an overflow raises
        # before the range check or the call can use the value.
        if expr_has_checked_arith(expr, scalar_params):
            emitl("(void)({0});".format(raw_c))
            for line in _ovf_raise_lines(func_name, "map: {0} = {1}".format(p.name, _expr_to_source(expr))):
                emitl(line)
        # Range check before narrowing (see _NARROW_INT_RANGE and
        # _WIDE_INT_ROUND_TRIP).
        if (
            not p.is_pointer
            and (p.base_type in _NARROW_INT_RANGE or p.base_type in _WIDE_INT_ROUND_TRIP)
            and _expr_needs_range_check(expr, scalar_params)
            and (p.base_type not in ("intptr_t", "ptrdiff_t") or _expr_uses_int_scalar(expr, scalar_params))
        ):
            if p.base_type in _NARROW_INT_RANGE:
                lo, hi = _NARROW_INT_RANGE[p.base_type]
                cond = "(long long)({0}) < (long long){1} || (long long)({0}) > (long long){2}".format(raw_c, lo, hi)
            else:
                cond = _WIDE_INT_ROUND_TRIP[p.base_type].format(raw_c)
            emitl("if ({0}) {{".format(cond))
            emitl("    PyErr_SetString(PyExc_ValueError,")
            emitl(
                '        "{0} out of range for C {1} {2}");'.format(
                    _escape_c_str(_expr_to_source(expr)), p.base_type, p.name
                )
            )
            emitl("    return NULL;")
            emitl("}")
        args.append(arg_c)

    call_str = c_name + "(" + ", ".join(args) + ")"

    has_outputs = bool(outputs)
    has_ret = ol.return_type and ol.return_type != "void" and ol.return_type is not None

    # GIL release: save before C call
    if gil_release_call:
        b.gil_save("_c2py_do_gil", "_c2py_thread_state", indent)

    # Timing: start
    if timing:
        emitl("if (_c2py_do_time) _c2py_ct0 = c2py_ticks();")

    if not has_outputs:
        if ol.return_type in ("void", None):
            emitl(call_str + ";")
        elif _is_value_ret(ol.return_type):
            # C89: open a block so the result variable heads it
            emitl("{")
            emitl("    {0} _ret;".format(ol.return_type))
            emitl("    _ret = " + call_str + ";")
        else:
            emitl("/* unknown return type: {0} */".format(ol.return_type))
            emitl(call_str + ";")

        # GIL restore (for no-outputs path, before PyObject creation)
        if gil_release_call:
            b.gil_restore("_c2py_do_gil", "_c2py_thread_state", indent)

        if timing:
            emitl("if (_c2py_do_time) {")
            emitl("    _c2py_ct1 = c2py_ticks();")
            emitl("    c2py_perf_record_call(&{0}, _c2py_ct0, _c2py_ct1);".format(perf_name))
            emitl("}")

        if ol.return_type in ("void", None):
            emitl("Py_RETURN_NONE;")
        elif ol.return_type == "int":
            emitl("    return PyLong_FromLong((long)_ret);")
            emitl("}")
        elif ol.return_type == "float":
            emitl("    return PyFloat_FromDouble((double)_ret);")
            emitl("}")
        elif ol.return_type == "double":
            emitl("    return PyFloat_FromDouble(_ret);")
            emitl("}")
        elif _is_ptr_ret(ol.return_type):
            emitl("    return PyLong_FromVoidPtr((void *)_ret);")
            emitl("}")
        else:
            emitl("Py_RETURN_NONE;")
        return

    # Output scalar handling.  Everything below sits in one block opened
    # here so that its declarations head the block (C89).  Every path
    # through the block ends in a return.
    out_items = []
    n_out = len(outputs) + (1 if has_ret else 0)
    emitl("{")
    if has_ret:
        ret_var = "_c2py_retval"
        rtype = ol.return_type if _is_value_ret(ol.return_type) else "int"
        emitl("    {0} {1};".format(rtype, ret_var))
    if n_out > 1:
        emitl("    PyObject *_c2py_tup;")
        for i in range(n_out):
            emitl("    PyObject *_c2py_obj{0};".format(i))
    if has_ret:
        if _is_value_ret(ol.return_type):
            emitl("    {0} = {1};".format(ret_var, call_str))
        else:
            emitl("/* unknown return type: {0} */".format(ol.return_type))
            emitl(call_str + ";")
            emitl("{0} = 0;".format(ret_var))
        out_items.append(("ret", ol.return_type, ret_var))
    else:
        emitl(call_str + ";")

    # GIL restore before Python object construction
    if gil_release_call:
        b.gil_restore("_c2py_do_gil", "_c2py_thread_state", indent)

    if timing:
        emitl("if (_c2py_do_time) {")
        emitl("    _c2py_ct1 = c2py_ticks();")
        emitl("    c2py_perf_record_call(&{0}, _c2py_ct0, _c2py_ct1);".format(perf_name))
        emitl("}")

    for p in ol.params:
        if p.name in outputs:
            ctype = outputs[p.name]
            var_name = "_out_{0}".format(p.name)
            out_items.append((p.name, ctype, var_name))

    n = len(out_items)
    if n == 1:
        ctype = out_items[0][1]
        val = out_items[0][2]
        emitl("return {0};".format(_OUTPUT_FROM_C[ctype].format(val)))
    else:
        b.emit_tuple_new(n, indent)
        for i, (name, ctype, val) in enumerate(out_items):
            b.emit_output(i, val, ctype, indent)
        emitl("return _c2py_tup;")
    emitl("}")


# ---------------------------------------------------------------------------


# ---- Module support ----
def _emit_module_init(b, module_def, has_free_threading, has_gil_release):
    name = module_def.name
    has_timing = module_def.timing
    has_variants = any(any(ol.variants for ol in f.overloads) for f in module_def.functions)
    has_attrs = module_def.constants or has_timing or has_gil_release
    mod_doc = _mod_doc(module_def)
    mod_doc_c = _escape_c_str(mod_doc) if mod_doc else None

    b.emit("")
    b.emit("/* " + "-" * 44 + " */")
    b.emit("/* Module definition                          */")
    b.emit("/* " + "-" * 44 + " */")
    b.emit("")

    # Emit each docstring once as a static array.  Both method tables (and
    # the module defs) reference it, instead of embedding two copies of the
    # same long literal -- the largest single redundancy in generated output.
    for func in module_def.functions:
        b.emit('static const char _doc_{0}[] = "{1}";'.format(func.name, _escape_c_str(_doc(func))))
    if mod_doc_c:
        b.emit('static const char _module_doc[] = "{0}";'.format(mod_doc_c))
    b.emit("")

    # VARARGS method table
    b.emit("static PyMethodDef _methods_varargs[] = {")
    for func in module_def.functions:
        b.emit('    {{"{}", (PyCFunction)_{}_wrapper, METH_VARARGS, _doc_{}}},'.format(func.name, func.name, func.name))
    if has_variants:
        for func in module_def.functions:
            if any(ol.variants for ol in func.overloads):
                b.emit('    {{"_rebind_{0}", (PyCFunction)_rebind_{0}, METH_VARARGS,'.format(func.name))
                b.emit('     "rebind variant for {0}"}},'.format(func.name))
                b.emit('    {{"_variants_{0}", (PyCFunction)_variants_{0}, METH_VARARGS,'.format(func.name))
                b.emit('     "list variant names for {0}"}},'.format(func.name))
    if has_timing:
        b.emit('    {"_c2py_tick_frequency", (PyCFunction)__c2py_tick_frequency,' " METH_VARARGS,")
        b.emit('     "return tick source frequency in Hz"},')
        b.emit('    {"_c2py_ticks_to_ns", (PyCFunction)__c2py_ticks_to_ns,' " METH_VARARGS,")
        b.emit('     "convert (ticks, freq_hz) to nanoseconds"},')
        b.emit('    {"_c2py_perf_read", (PyCFunction)_c2py_perf_read,' " METH_VARARGS,")
        b.emit('     "read perf data into uint64 buffer"},')
        b.emit('    {"_c2py_perf_meta", (PyCFunction)_c2py_perf_meta,' " METH_VARARGS,")
        b.emit('     "get perf metadata tuple"},')
        b.emit('    {"_c2py_perf_reset", (PyCFunction)_c2py_perf_reset,' " METH_VARARGS,")
        b.emit('     "reset perf counter"},')
        b.emit('    {"_c2py_perf_get_enabled", (PyCFunction)_c2py_perf_get_enabled,' " METH_VARARGS,")
        b.emit('     "get timing enabled flag"},')
        b.emit('    {"_c2py_perf_set_enabled", (PyCFunction)_c2py_perf_set_enabled,' " METH_VARARGS,")
        b.emit('     "set timing enabled flag"},')
        b.emit('    {"_c2py_set_tick_source", (PyCFunction)__c2py_set_tick_source,' " METH_VARARGS,")
        b.emit('     "set tick source (\\"clock\\" or \\"cycle\\")"},')
    b.emit("    {NULL, NULL, 0, NULL}")
    b.emit("};")
    b.emit("")

    # FASTCALL method table
    b.emit("static PyMethodDef _methods_fastcall[] = {")
    for func in module_def.functions:
        b.emit(
            '    {{"{}", (PyCFunction)_{}_fastcall, METH_FASTCALL, _doc_{}}},'.format(func.name, func.name, func.name)
        )
    if has_variants:
        for func in module_def.functions:
            if any(ol.variants for ol in func.overloads):
                b.emit('    {{"_rebind_{0}", (PyCFunction)_rebind_{0}, METH_VARARGS,'.format(func.name))
                b.emit('     "rebind variant for {0}"}},'.format(func.name))
                b.emit('    {{"_variants_{0}", (PyCFunction)_variants_{0}, METH_VARARGS,'.format(func.name))
                b.emit('     "list variant names for {0}"}},'.format(func.name))
    if has_timing:
        b.emit('    {"_c2py_tick_frequency", (PyCFunction)__c2py_tick_frequency,' " METH_VARARGS,")
        b.emit('     "return tick source frequency in Hz"},')
        b.emit('    {"_c2py_ticks_to_ns", (PyCFunction)__c2py_ticks_to_ns,' " METH_VARARGS,")
        b.emit('     "convert (ticks, freq_hz) to nanoseconds"},')
        b.emit('    {"_c2py_perf_read", (PyCFunction)_c2py_perf_read,' " METH_VARARGS,")
        b.emit('     "read perf data into uint64 buffer"},')
        b.emit('    {"_c2py_perf_meta", (PyCFunction)_c2py_perf_meta,' " METH_VARARGS,")
        b.emit('     "get perf metadata tuple"},')
        b.emit('    {"_c2py_perf_reset", (PyCFunction)_c2py_perf_reset,' " METH_VARARGS,")
        b.emit('     "reset perf counter"},')
        b.emit('    {"_c2py_perf_get_enabled", (PyCFunction)_c2py_perf_get_enabled,' " METH_VARARGS,")
        b.emit('     "get timing enabled flag"},')
        b.emit('    {"_c2py_perf_set_enabled", (PyCFunction)_c2py_perf_set_enabled,' " METH_VARARGS,")
        b.emit('     "set timing enabled flag"},')
        b.emit('    {"_c2py_set_tick_source", (PyCFunction)__c2py_set_tick_source,' " METH_VARARGS,")
        b.emit('     "set tick source (\\"clock\\" or \\"cycle\\")"},')
    b.emit("    {NULL, NULL, 0, NULL}")
    b.emit("};")
    b.emit("")

    # Module definition struct
    b.emit("static PyModuleDef _module_def = {")
    b.emit("    PyModuleDef_HEAD_INIT,")
    b.emit('    "{}",'.format(name))
    if mod_doc_c:
        b.emit("    _module_doc,")
    else:
        b.emit("    NULL,")
    b.emit("    -1,")
    b.emit("    NULL,  /* methods set at init */")
    b.emit("    NULL, NULL, NULL, NULL")
    b.emit("};")
    b.emit("")

    b.emit("static PyModuleDef_FT _module_def_ft = {")
    b.emit("    PyModuleDef_HEAD_INIT_FT,")
    b.emit('    "{}",'.format(name))
    if mod_doc_c:
        b.emit("    _module_doc,")
    else:
        b.emit("    NULL,")
    b.emit("    -1,")
    b.emit("    NULL,  /* methods set at init */")
    b.emit("    NULL,  /* m_slots = NULL (single-phase init; PyUnstable_Module_SetGIL handles FT) */")
    b.emit("    NULL, NULL, NULL")
    b.emit("};")
    b.emit("")

    # Resolve calls for variants
    resolve_calls = []
    if has_variants:
        for func in module_def.functions:
            if any(ol.variants for ol in func.overloads):
                resolve_calls.append("    _resolve_{}();".format(func.name))

    if has_attrs:
        # Takes ownership of val (SetAttrString does not steal) and
        # reports a NULL val, i.e. a failed constructor, as failure.
        b.emit("static int _c2py_set_attr(PyObject *module, const char *name,")
        b.emit("                          PyObject *val) {")
        b.emit("    if (val == NULL) return -1;")
        b.emit("    c2py_set_module_attr(module, name, val);")
        b.emit("    Py_DECREF(val);")
        b.emit("    return PyErr_Occurred() ? -1 : 0;")
        b.emit("}")
        b.emit("")
    # PyInit (Python 3)
    b.emit("C2PY_EXPORT PyObject* PyInit_{}(void) {{".format(name))
    b.emit("    PyObject *module = NULL;")
    b.emit("    PyMethodDef *methods;")
    b.emit("")
    b.emit("    if (c2py_runtime_init() != 0) {")
    b.emit('        c2py_runtime_init_failed("{}");'.format(name))
    b.emit("        return NULL;  /* ImportError is set */")
    b.emit("    }")
    for rc in resolve_calls:
        b.emit(rc)
    b.emit("")
    b.emit("    methods = C2PY.use_fastcall" " ? _methods_fastcall : _methods_varargs;")
    b.emit("")
    b.emit("    if (C2PY.is_free_threaded) {")
    b.emit("        _module_def_ft.m_methods = methods;")
    b.emit("        if (C2PY.Module_Create2 != NULL) {")
    b.emit("            module = C2PY.Module_Create2(" "(PyModuleDef*)&_module_def_ft, 3);")
    b.emit("        }")
    b.emit("    } else {")
    b.emit("        _module_def.m_methods = methods;")
    if has_attrs:
        b.emit("        if (C2PY.Module_Create2 != NULL) {")
        b.emit("            module = C2PY.Module_Create2(&_module_def, 3);")
        b.emit("        } else {")
        b.emit("            /* Fallback for Python 2.7 where PyModuleDef" " is not supported */")
        b.emit("            module = C2PY.InitModule_2_7(" '"{}", methods);'.format(name))
        b.emit("        }")
    else:
        b.emit("        if (C2PY.Module_Create2 != NULL) {")
        b.emit("            module = C2PY.Module_Create2(&_module_def, 3);")
        b.emit("        } else {")
        b.emit("            module = C2PY.InitModule_2_7(" '"{}", methods);'.format(name))
        b.emit("        }")
    b.emit("    }")
    b.emit("")
    b.emit("    if (module != NULL) {")
    _emit_constants(b, module_def, "{ Py_DECREF(module); return NULL; }")
    if has_free_threading:
        b.emit("        if (C2PY.Unstable_Module_SetGIL != NULL) {")
        b.emit("            C2PY.Unstable_Module_SetGIL(module, (void*)1);" "  /* Py_MOD_GIL_NOT_USED */")
        b.emit("        }")
    b.emit("    }")
    b.emit("    return module;")
    b.emit("}")
    b.emit("")

    # Python 2.7 init
    b.emit("C2PY_EXPORT void init{}(void) {{".format(name))
    b.emit("    PyObject *module;")
    b.emit("")
    b.emit("    if (c2py_runtime_init() != 0) {")
    b.emit('        c2py_runtime_init_failed("{}");'.format(name))
    b.emit("        return;")
    b.emit("    }")
    for rc in resolve_calls:
        b.emit(rc)
    # Match original: resolve_calls always emitted (even if empty, adds blank line)
    if not resolve_calls:
        b.emit("")
    b.emit('    module = C2PY.InitModule_2_7("{}",'.format(name))
    b.emit("        C2PY.use_fastcall ? _methods_fastcall : _methods_varargs);")
    b.emit("    if (module != NULL) {")
    _emit_constants(b, module_def, "return;")  # module is borrowed on 2.7
    b.emit("    }")
    b.emit("}")


# ---------------------------------------------------------------------------
# Utility and emit functions
# ---------------------------------------------------------------------------


# ---- Expression transpilation ----
def _get_buf_flags(buf_param, func):
    """Determine PyObject_GetBuffer flags for a buffer param.

    NOTE: Buffer writability is determined per-function, not per-selected-overload.
    If any overload (including variants) writes to a buffer, the buffer is acquired
    as PyBUF_WRITABLE for ALL dispatch paths. Callers must provide writable buffers
    even when the selected overload only reads.

    Returns a string like "PyBUF_STRIDES | PyBUF_FORMAT" or
    "PyBUF_WRITABLE | PyBUF_STRIDES | PyBUF_FORMAT".
    """
    is_writable = False
    for ol in func.overloads:
        if ol.variants:
            for v in ol.variants:
                for cp in v.params:
                    if cp.is_pointer and not cp.is_const:
                        expr = ol.map_exprs.get(cp.name)
                        if expr is not None and _expr_refers_to(expr, buf_param.name):
                            is_writable = True
                            break
                if is_writable:
                    break
        else:
            for cp in ol.params:
                if cp.is_pointer and not cp.is_const:
                    expr = ol.map_exprs.get(cp.name)
                    if expr is not None and _expr_refers_to(expr, buf_param.name):
                        is_writable = True
                        break
        if is_writable:
            break

    if is_writable:
        return "PyBUF_WRITABLE | PyBUF_STRIDES | PyBUF_FORMAT"
    else:
        return "PyBUF_STRIDES | PyBUF_FORMAT"


# ---- Expression helpers ----
def _check_arg_varname(expr):
    """Extract the primary Python argument name from a check expression.

    Walks the left side of Compare/BinOp nodes and through Attr/Subscript
    wrappers to find the root Var node. Returns None if no variable found.
    """
    if expr is None:
        return None
    if isinstance(expr, Var):
        return expr.name
    if isinstance(expr, Attr):
        return _check_arg_varname(expr.obj)
    if isinstance(expr, Subscript):
        return _check_arg_varname(expr.obj)
    if isinstance(expr, Compare):
        return _check_arg_varname(expr.left)
    if isinstance(expr, BinOp):
        return _check_arg_varname(expr.left)
    if isinstance(expr, UnaryOp):
        return _check_arg_varname(expr.operand)
    return None


def _make_compare_diag(compare, buf_params, scalar_params, name):
    """Generate diagnostic C code for a Compare expression."""
    left = compare.left
    right = compare.right
    op = compare.op

    left_c = _expr_to_c(left, buf_params, scalar_params, None)
    right_c = _expr_to_c(right, buf_params, scalar_params, None)
    source = _expr_to_source(compare)

    # Build error message prefix with function name and arg name
    argname = _check_arg_varname(left)
    if argname:
        prefix = "{0}: arg '{1}' check failed: ".format(name, argname)
    else:
        prefix = "{0}: check failed: ".format(name)

    # Determine if either side is a format attribute
    left_is_format = isinstance(left, Attr) and left.attr == "format"
    right_is_format = isinstance(right, Attr) and right.attr == "format"

    # Format comparison: show actual format chars
    if left_is_format and isinstance(right, StrLit) and len(right.value) == 1:
        escaped_src = _escape_c_str(source)
        lines = [
            "char _c2py_err[256];",
            'const char *_fmt = {0} ? {0} : "(null)";'.format(left_c),
            "snprintf(_c2py_err, sizeof(_c2py_err), "
            "\"{0}{1} (got format='%s')\", _fmt);".format(prefix, escaped_src),
        ]
        return lines
    if right_is_format and isinstance(left, StrLit) and len(left.value) == 1:
        escaped_src = _escape_c_str(source)
        lines = [
            "char _c2py_err[256];",
            'const char *_fmt = {0} ? {0} : "(null)";'.format(right_c),
            "snprintf(_c2py_err, sizeof(_c2py_err), "
            "\"{0}{1} (got format='%s')\", _fmt);".format(prefix, escaped_src),
        ]
        return lines

    # Format vs format comparison
    if left_is_format and right_is_format:
        escaped_src = _escape_c_str(source)
        lines = [
            "char _c2py_err[256];",
            'const char *_fmt_l = {0} ? {0} : "(null)";'.format(left_c),
            'const char *_fmt_r = {0} ? {0} : "(null)";'.format(right_c),
            "snprintf(_c2py_err, sizeof(_c2py_err), "
            "\"{0}{1} (got '%s' vs '%s')\", _fmt_l, _fmt_r);".format(prefix, escaped_src),
        ]
        return lines

    # Generic numeric comparison: show both sides as int
    if _is_simple_expr(left) and _is_simple_expr(right):
        escaped_src = _escape_c_str(source)
        # Detect slow_axis == 0 (from array-dim notation or user checks)
        # and add a clarifying message about C-contiguous requirement.
        if (
            isinstance(left, Attr)
            and left.attr == "slow_axis"
            and op == "=="
            and isinstance(right, IntLit)
            and right.value == 0
        ):
            lines = [
                "char _c2py_err[256];",
                "snprintf(_c2py_err, sizeof(_c2py_err), "
                '"{0}{1} (got " C2PY_LLD "). '
                'Buffer must be C-contiguous (use slow_axis=0 or [][] notation).",'
                " (long long)({2}));".format(prefix, escaped_src, left_c),
            ]
        else:
            lines = [
                "char _c2py_err[256];",
                "snprintf(_c2py_err, sizeof(_c2py_err), "
                '"{0}{1} (got " C2PY_LLD " vs " C2PY_LLD ")",'
                " (long long)({2}), (long long)({3}));".format(prefix, escaped_src, left_c, right_c),
            ]
        return lines

    return None


# ---- Check emission and diagnostics ----
def _make_check_diag(check, buf_params, scalar_params, name):
    """Generate C code to capture actual runtime values for a check failure message.

    Returns a list of C code lines (strings) that produce a diagnostic,
    ending with a snprintf into _c2py_err. Returns None if diagnostics
    cannot be generated for this expression shape.
    """
    if isinstance(check, Compare):
        return _make_compare_diag(check, buf_params, scalar_params, name)
    elif isinstance(check, BinOp):
        left_diag = _make_check_diag(check.left, buf_params, scalar_params, name)
        if left_diag is not None:
            return left_diag
        return _make_check_diag(check.right, buf_params, scalar_params, name)
    return None


# ---- Check emission and diagnostics ----
def _emit_check(b, check, buf_params, scalar_params, name):
    """Emit a check that raises if condition is false.

    For single-char format comparisons on old buffers (format == NULL),
    the generated expression already uses !format || ... to pass safely.
    For two-sided format comparisons, NULL == NULL passes correctly.

    Includes actual runtime values in the failure message when possible.
    """
    c_expr = _expr_to_c(check, buf_params, scalar_params, None)
    msg = _expr_to_source(check)
    diag = _make_check_diag(check, buf_params, scalar_params, name)
    if expr_has_checked_arith(check, scalar_params):
        b.emit("    if (!(" + c_expr + ") || _c2py_ovf) {")
        for line in _ovf_raise_lines(name, "check: " + msg):
            b.emit("        " + line)
    else:
        b.emit("    if (!(" + c_expr + ")) {")
    if diag:
        b.emit("        " + diag[0])
        if len(diag) > 1:
            for d in diag[1:]:
                b.emit("        " + d)
        b.emit("        PyErr_SetString(PyExc_ValueError, _c2py_err);")
    else:
        argname = _check_arg_varname(check)
        if argname:
            prefix_fb = "{0}: arg '{1}' check failed: ".format(name, argname)
        else:
            prefix_fb = "{0}: check failed: ".format(name)
        b.emit('        PyErr_SetString(PyExc_ValueError, "' + prefix_fb + _escape_c_str(msg) + '");')
    b.emit("        return NULL;")
    b.emit("    }")


def _emit_derived_check(b, buf, check, buf_params, scalar_params, name):
    """Emit a check derived from a C pointee type (see _implied_format_checks).

    Same shape as _emit_check, but the message always quotes the whole
    derived condition and reports both the format and the itemsize."""
    src = _expr_to_source(check)
    ctypes = _pointee_types_for(buf, src)
    if ctypes:
        hint = "; the C parameter is {0} *: pass a buffer of that element type".format(" or ".join(ctypes))
    else:
        hint = "; pass a buffer of the C parameter's element type"
    hint += ", or set check_format: False in the .c2py to reinterpret the memory"
    b.emit("    /* derived check: {0} */".format(src))
    b.emit("    if (!(" + _expr_to_c(check, buf_params, scalar_params, None) + ")) {")
    b.emit("        char _c2py_err[512];")
    b.emit('        const char *_fmt = info_{0}->format ? info_{0}->format : "(null)";'.format(buf))
    b.emit(
        "        snprintf(_c2py_err, sizeof(_c2py_err), "
        "\"{0}: arg '{1}' check failed: {2} (got format='%s', itemsize=\" C2PY_LLD \"){3}\", "
        "_fmt, (long long)info_{1}->itemsize);".format(
            name, buf, _escape_c_str(src), _escape_c_str(hint).replace("%", "%%")
        )
    )
    b.emit("        PyErr_SetString(PyExc_ValueError, _c2py_err);")
    b.emit("        return NULL;")
    b.emit("    }")


# ---- Check emission and diagnostics ----
def _emit_default_raise_body(b, default_raise, buf_params=None):
    """Emit the body of a default raise block."""
    if ":" in default_raise:
        exc_type, msg = default_raise.split(":", 1)
        exc_type = exc_type.strip()
        msg = msg.strip()
    else:
        exc_type = "TypeError"
        msg = default_raise
    exc_name = "PyExc_" + exc_type
    b.emit("        PyErr_SetString(" + exc_name + ', "{}");'.format(_escape_c_str(msg)))
    b.emit("        return NULL;")


# ---------------------------------------------------------------------------
# _wrapper function (arg parsing, buffer acquire, cleanup)
# ---------------------------------------------------------------------------


# ---- Buffer and wrapper helpers ----
def _collect_void_ptr_names(func):
    """Return set of scalar param names that map to C void* in any overload."""
    if func is None:
        return set()
    scalar_names = set(p.name for p in func.py_params if p.pytype == "int")
    result = set()
    for ol in func.overloads:
        if ol.variants:
            entries = [(v.params, ol.map_exprs) for v in ol.variants]
        else:
            entries = [(ol.params, ol.map_exprs)]
        for params, map_exprs in entries:
            for cp in params:
                if cp.is_pointer and cp.base_type == "void":
                    expr = map_exprs.get(cp.name)
                    if expr is not None and isinstance(expr, Var) and expr.name in scalar_names:
                        result.add(expr.name)
    return result


# ---- Buffer and wrapper helpers ----
def _emit_wrapper_locals(b, buf_params, scalar_params, func, timing=False):
    """Emit local variable declarations shared by both wrappers."""
    void_ptr_names = _collect_void_ptr_names(func)
    for p in buf_params:
        b.emit("    PyObject *py_" + p.name + " = NULL;")
    for p in scalar_params:
        default_val = p.default
        if p.pytype == "int":
            if p.name in void_ptr_names:
                if default_val is None:
                    b.emit("    intptr_t c_%s = 0;" % p.name)
                else:
                    b.emit("    intptr_t c_%s = %s;" % (p.name, _int_literal(default_val)))
            else:
                if default_val is None:
                    b.emit("    long long c_%s = 0;" % p.name)
                else:
                    b.emit("    long long c_%s = %s;" % (p.name, _int_literal(default_val)))
        else:
            if default_val is None:
                b.emit("    double c_%s = 0.0;" % p.name)
            else:
                b.emit("    double c_%s = %s;" % (p.name, _float_literal(default_val)))

    planes = getattr(func, "planes", None) or {}
    for p in buf_params:
        b.declare_buffer("info_" + p.name, planes.get(p.name, 0))

    b.emit("    PyObject *ret = NULL;")

    if timing:
        b.emit("    int _c2py_do_time = _c2py_timing_enabled;")
        b.emit("    uint64_t _c2py_t0 = 0, _c2py_t1 = 0, _c2py_t2 = 0;")
        b.emit("    if (_c2py_do_time) _c2py_t0 = c2py_ticks();")

    b.emit("")


# ---------------------------------------------------------------------------
# Expression transpiler: AST -> C code string
# ---------------------------------------------------------------------------


# ---- Buffer and wrapper helpers ----
def _collect_buf_formats(func):
    """Return {buffer_param_name: (sorted format chars, sorted itemsizes)}.

    Collects the union of format chars that appear in any `when:` dispatch
    condition (flat overloads and group-level conditions) for each buffer
    parameter, plus any `<buf>.itemsize == N` fallback alternatives written
    alongside them (used to accept platform-equivalent PEP 3118 chars, e.g.
    numpy's 'L' for uint32 on Windows/LLP64 where sizeof(long) == 4).
    Buffers that are never dispatched on `.format`/`.itemsize` are omitted.
    """
    result = {}
    for ol in func.overloads:
        exprs = []
        if ol.when_expr is not None:
            exprs.append(ol.when_expr)
        if ol.variants:
            for v in ol.variants:
                if v.when_expr is not None:
                    exprs.append(v.when_expr)
        for e in exprs:
            for p in func.py_params:
                if p.pytype != "buffer":
                    continue
                chars = set()
                itemsizes = set()
                _extract_fmt_from_expr(e, p.name, chars)
                _extract_itemsize_from_expr(e, p.name, itemsizes)
                if chars or itemsizes:
                    entry = result.setdefault(p.name, [set(), set()])
                    entry[0].update(chars)
                    entry[1].update(itemsizes)
    return {k: (sorted(chars), sorted(itemsizes)) for k, (chars, itemsizes) in result.items()}


def _py_param_position(func, param_name):
    """Return the 1-based position of a Python param in the function signature."""
    for idx, p in enumerate(func.py_params):
        if p.name == param_name:
            return idx + 1
    return 0


def _emit_decode_dtype_check(b, func, p, supported_chars, supported_itemsizes):
    """Emit a decode-time dtype check for a buffer that participates in
    `when:` format dispatch.

    Validation happens at the point the buffer argument is decoded, one
    argument at a time, so an unsupported type is reported naming the
    argument, its 1-based position in the call, and the received PEP 3118
    format string -- instead of an opaque SystemError from a later
    dispatch failure. Uses c2py_format_type, which rejects non-native byte
    order and complex/struct formats.

    `supported_itemsizes` comes from `<buf>.itemsize == N` fallback
    alternatives in the `when:` condition -- these accept any format char
    whose element size matches, which is required for PEP 3118 chars that
    are platform-sized (e.g. numpy reports 'L' rather than 'I' for a
    uint32 array on Windows/LLP64, where sizeof(long) == 4). Without this,
    a decode-time check built from format chars alone would reject valid
    buffers on platforms where numpy picks a different (but same-width)
    format char than it does on Linux.
    """
    name = func.name
    pos = _py_param_position(func, p.name)
    planes = getattr(func, "planes", None) or {}
    info_expr = "pinfo_{0}.base".format(p.name) if p.name in planes else "info_{0}".format(p.name)
    cmp_parts = ["_last == '{0}'".format(c) for c in supported_chars]
    cmp_parts.extend("{0}.itemsize == {1}".format(info_expr, sz) for sz in supported_itemsizes)
    last_cmp = " || ".join(cmp_parts)
    expected_parts = []
    if supported_chars:
        expected_parts.append(", ".join(supported_chars))
    if supported_itemsizes:
        expected_parts.append("itemsize in ({0})".format(", ".join(str(sz) for sz in supported_itemsizes)))
    expected = "; or ".join(expected_parts)
    b.emit("    /* decode-time dtype check: {0} */".format(p.name))
    b.emit("    {")
    b.emit('        const char *_fmt = {0}.format ? {0}.format : "B";'.format(info_expr))
    b.emit("        char _last = c2py_format_type(_fmt);")
    b.emit("        if (!(_last && ({0}))) {{".format(last_cmp))
    b.emit("            PyErr_Format(PyExc_TypeError,")
    b.emit(
        "                \"{0}: argument {1} ({2}) has unsupported format '%s'; expected formats: {3}\",".format(
            name, pos, p.name, expected
        )
    )
    b.emit("                _fmt);")
    b.emit("            goto cleanup;")
    b.emit("        }")
    b.emit("    }")
    # Ensure the 'cleanup:' label is emitted even when this is the first buffer.
    b._has_goto_cleanup = True


def _emit_wrapper_body(b, func, buf_params, scalar_params, name, timing=False):
    """Emit the shared wrapper body: buffer init, acquire, checks, impl call, cleanup."""
    perf_name = "_perf_" + name

    # Reset buffer pins (zeroed Py_buffer, kind NONE) so cleanup is a no-op
    for p in buf_params:
        b.emit_buf_pin_init("info_" + p.name)
    b.emit("")

    buf_formats = _collect_buf_formats(func)

    # Acquire buffers (first: return NULL on failure, subsequent: goto cleanup)
    for i, p in enumerate(buf_params):
        flags = _get_buf_flags(p, func)
        want_write = "PyBUF_WRITABLE" in flags
        write_val = "C2PY_BUF_WRITE" if want_write else "C2PY_BUF_READ"
        b.acquire_buffer("info_" + p.name, "py_" + p.name, write_val, name)
        # Decode-time dtype validation: report the offending arg at the point
        # its buffer is decoded, one argument at a time.
        if p.name in buf_formats:
            chars, itemsizes = buf_formats[p.name]
            _emit_decode_dtype_check(b, func, p, chars, itemsizes)
        b.emit("")

    # Restrict checks (opt out per-function with check_aliasing: false)
    if getattr(func, "check_aliasing", True):
        b.emit_restrict_checks(buf_params, func)

    # Call impl (with timing ticks around it)
    planes = getattr(func, "planes", None) or {}
    impl_args = []
    for p in buf_params:
        if p.name in planes:
            impl_args.append("&pinfo_" + p.name)
        else:
            impl_args.append("&info_" + p.name)
    for p in scalar_params:
        impl_args.append("c_" + p.name)

    if timing:
        b.emit("    if (_c2py_do_time) _c2py_t1 = c2py_ticks();")
    b.emit("    ret = _{0}_impl({1});".format(name, ", ".join(impl_args)))
    if timing:
        b.emit("    if (_c2py_do_time) _c2py_t2 = c2py_ticks();")
    b.emit("")

    # Cleanup
    b.enter_cleanup()

    if timing:
        b.emit("")
        b.emit("    if (_c2py_do_time) {")
        b.emit("        c2py_perf_record(&{0}, _c2py_t0, _c2py_t1, _c2py_t2, c2py_ticks());".format(perf_name))
        b.emit("    }")

    b.emit("    return ret;")


# ---- Buffer and wrapper helpers ----
def _emit_varargs_wrapper(b, func, buf_params, scalar_params, timing):
    """Emit the METH_VARARGS wrapper as a thin shim over the FASTCALL one.

    Both entry points exist so one .so runs on 2.7-3.15; argument coercion
    and the whole marshalling body live in _<name>_fastcall.  This shim
    only unpacks the args tuple into a fixed stack array (no allocation)
    and forwards, so the acquisition/checks/cleanup code is emitted once
    per method instead of once per calling convention.
    """
    name = func.name
    nparams = len(func.py_params)
    argc = nparams if nparams > 0 else 1

    b.emit("static PyObject*")
    b.emit("_" + name + "_wrapper(PyObject *self, PyObject *args)")
    b.emit("{")
    b.emit("    PyObject *argv[{0}];".format(argc))
    b.emit("    Py_ssize_t nargs = PyTuple_Size(args);")
    b.emit("    Py_ssize_t _i;")
    b.emit("    if (nargs < 0) return NULL;")
    b.emit("    if (nargs > {0}) {{".format(nparams))
    b.emit("        PyErr_SetString(PyExc_TypeError,")
    if nparams == 1:
        b.emit('            "{0} expects 1 argument");'.format(name))
    else:
        b.emit('            "{0} expects at most {1} arguments");'.format(name, nparams))
    b.emit("        return NULL;")
    b.emit("    }")
    b.emit("    for (_i = 0; _i < nargs; _i++) {")
    b.emit("        argv[_i] = PyTuple_GetItem(args, _i);")
    b.emit("        if (argv[_i] == NULL) return NULL;")
    b.emit("    }")
    b.emit("    return _{0}_fastcall(self, argv, nargs);".format(name))
    b.emit("}")
    b.emit("")


# ---- Buffer and wrapper helpers ----
def _emit_fastcall_wrapper(b, func, buf_params, scalar_params, timing):
    """Emit the METH_FASTCALL wrapper (Python >= 3.12)."""
    name = func.name
    all_params = func.py_params

    b.emit("static PyObject*")
    b.emit("_" + name + "_fastcall(PyObject *self, PyObject *const *args, Py_ssize_t nargs)")
    b.emit("{")

    # Local variables
    _emit_wrapper_locals(b, buf_params, scalar_params, func, timing)

    # Arg count check (handle optional params with defaults)
    total = len(all_params)
    min_req = sum(1 for p in all_params if p.default is None)
    if min_req == total:
        b.emit("    if (nargs != {0}) {{".format(total))
        b.emit("        PyErr_SetString(PyExc_TypeError,")
        b.emit('            "{0} expects {1} argument{2}");'.format(name, total, "s" if total != 1 else ""))
        b.emit("        return NULL;")
        b.emit("    }")
    else:
        b.emit("    if (nargs < {0} || nargs > {1}) {{".format(min_req, total))
        b.emit("        PyErr_SetString(PyExc_TypeError,")
        b.emit('            "{0} expects {1} to {2} arguments");'.format(name, min_req, total))
        b.emit("        return NULL;")
        b.emit("    }")
    b.emit("")

    # Extract args directly from the array (only up to nargs)
    void_ptr_names = _collect_void_ptr_names(func)
    idx = 0
    for p in all_params:
        is_optional = p.default is not None
        if p.pytype == "buffer":
            b.emit("    py_{0} = args[{1}];".format(p.name, idx))
        elif p.pytype == "int":
            b.emit(
                "    /* extract int: {0} from args[{1}]{2} */".format(p.name, idx, " (optional)" if is_optional else "")
            )
            if is_optional:
                b.emit("    if (nargs > {0}) {{".format(idx))
            else:
                b.emit("    {")
            if p.name in void_ptr_names:
                b.emit("        void *_c2py_vp;")
                b.emit("        if (c2py_as_voidptr(args[{0}], &_c2py_vp) != 0) return NULL;".format(idx))
                b.emit("        c_{0} = (intptr_t)_c2py_vp;".format(p.name))
            else:
                # Held as long long; each narrow C receiver is range-checked
                # at its call site (see _NARROW_INT_RANGE).
                b.emit("        long long _c2py_tmp = PyLong_AsLongLong(args[{0}]);".format(idx))
                b.emit("        if (_c2py_tmp == -1 && PyErr_Occurred()) return NULL;")
                b.emit("        c_{0} = _c2py_tmp;".format(p.name))
            b.emit("    }")
        else:
            b.emit(
                "    /* extract float: {0} from args[{1}]{2} */".format(
                    p.name, idx, " (optional)" if is_optional else ""
                )
            )
            if is_optional:
                b.emit("    if (nargs > {0}) {{".format(idx))
            else:
                b.emit("    {")
            b.emit("        double _c2py_tmp = PyFloat_AsDouble(args[{0}]);".format(idx))
            b.emit("        if (_c2py_tmp == -1.0 && PyErr_Occurred()) return NULL;")
            b.emit("        c_{0} = _c2py_tmp;".format(p.name))
            b.emit("    }")
        idx += 1

    b.emit("")

    # Shared body: buffer init, acquire, checks, impl, cleanup
    _emit_wrapper_body(b, func, buf_params, scalar_params, name, timing)

    b.emit("}")
    b.emit("")


# ---- Docstring generation ----
def _overload_map_lines(ol, indent):
    """Build Map: and Outputs: description lines for an overload or group.
    Returns a list of strings."""
    lines = []

    # Determine the C params to show maps for
    params = ol.params if ol.params else []
    if not params and ol.variants and ol.variants[0].params:
        params = ol.variants[0].params

    map_items = []
    for cp in params:
        expr = ol.map_exprs.get(cp.name)
        if expr is not None:
            expr_src = _expr_to_source(expr)
            if expr_src:
                map_items.append("{} = {} ({})".format(cp.name, expr_src, cp.ctype))

    if map_items:
        lines.append(indent + "Map: " + map_items[0])
        for m in map_items[1:]:
            lines.append(indent + "     " + m)

    outputs = getattr(ol, "outputs", {}) or {}
    if outputs:
        out_strs = sorted("{} ({})".format(k, v) for k, v in outputs.items())
        lines.append(indent + "Outputs: " + ", ".join(out_strs))

    return lines


# ---- Docstring generation ----
def _derive_param_info(param_name, checks, overloads):
    """Auto-derive parameter description info from checks and overloads.
    Returns a list of description strings (one per line)."""
    info = []

    # Derive format types from function-level checks and overload when conditions
    fmt_chars = set()
    for chk in checks:
        if isinstance(chk, Compare) and chk.op == "==":
            for side, other in [(chk.left, chk.right), (chk.right, chk.left)]:
                if (
                    isinstance(side, Attr)
                    and side.attr == "format"
                    and _expr_refers_to(side.obj, param_name)
                    and isinstance(other, StrLit)
                    and len(other.value) == 1
                ):
                    fmt_chars.add(other.value)
    for ol in overloads:
        if ol.when_expr:
            _extract_fmt_from_expr(ol.when_expr, param_name, fmt_chars)
        if ol.variants:
            for v in ol.variants:
                if v.when_expr:
                    _extract_fmt_from_expr(v.when_expr, param_name, fmt_chars)

    if fmt_chars:
        fmt_names = []
        for c in sorted(fmt_chars):
            ctype = _FORMAT_CHAR_TO_NAME.get(c, "?")
            fmt_names.append("{} (format '{}')".format(ctype, c))
        info.append("Type: " + " or ".join(fmt_names))

    # Derive writability from overload C params
    writable = False
    for ol in overloads:
        if ol.variants:
            for v in ol.variants:
                for cp in v.params:
                    if cp.is_pointer and not cp.is_const and _expr_refers_to(ol.map_exprs.get(cp.name), param_name):
                        writable = True
                        break
        else:
            for cp in ol.params:
                if cp.is_pointer and not cp.is_const and _expr_refers_to(ol.map_exprs.get(cp.name), param_name):
                    writable = True
                    break

    if writable:
        info.append("Writable")

    # Derive dimensionality and size relationships from checks
    for chk in checks:
        if isinstance(chk, Compare):
            left, right, op = chk.left, chk.right, chk.op
            if (
                isinstance(left, Attr)
                and left.attr == "ndim"
                and _expr_refers_to(left.obj, param_name)
                and op == "=="
                and isinstance(right, IntLit)
            ):
                info.append("Shape: {}D".format(right.value))
            elif (
                isinstance(left, Attr)
                and left.attr == "n"
                and _expr_refers_to(left.obj, param_name)
                and op in ("==", ">=", ">", "<=", "<")
                and isinstance(right, Attr)
                and right.attr == "n"
            ):
                other_name = _expr_to_source(right.obj)
                if other_name:
                    info.append("Size {} {}".format("must equal" if op == "==" else op, other_name))
            elif (
                isinstance(left, Subscript)
                and isinstance(left.obj, Attr)
                and left.obj.attr == "shape"
                and _expr_refers_to(left.obj.obj, param_name)
                and isinstance(right, IntLit)
                and op == "=="
            ):
                info.append("Axis {}: {} elements".format(left.index, right.value))

    return info


# ---- Module support ----
def _emit_constants(b, mod, fail):
    """Emit PyObject_SetAttrString calls for module-level integer constants,
    timing perf struct pointers (deprecated raw attrs + new _c2py_ attrs),
    and GIL release flags.  Each is set through _c2py_set_attr, which owns
    the new object; fail is the statement run when one fails."""
    has_gil = any(f.gil_release for f in mod.functions)
    if not mod.constants and not mod.timing and not has_gil:
        return
    if mod.constants:
        for cname, cvalue in sorted(mod.constants.items()):
            b.emit('        if (_c2py_set_attr(module, "{}",'.format(_escape_c_str(cname)))
            b.emit("            PyLong_FromLongLong({})) != 0)".format(_int_literal(cvalue)))
            b.emit("            " + fail)
    if mod.timing:
        b.emit('        if (_c2py_set_attr(module, "_c2py_cycle_counter_frequency",')
        b.emit("            PyLong_FromUnsignedLongLong(c2py_cycle_counter_frequency_hz)) != 0)")
        b.emit("            " + fail)
        handles = _perf_handles(mod)
        n_static = len(handles)
        active_funcs = _perf_active_funcs(mod)
        for func in mod.functions:
            b.emit('        if (_c2py_set_attr(module, "_c2py_perf_ptr_{0}",'.format(func.name))
            b.emit("            PyLong_FromLong({0}L)) != 0)".format(handles["_perf_" + func.name]))
            b.emit("            " + fail)
            for ol in func.overloads:
                if ol.variants:
                    ai = active_funcs.index(func.name)
                    b.emit('        if (_c2py_set_attr(module, "_c2py_active_ptr_{0}",'.format(func.name))
                    b.emit("            PyLong_FromLong({0}L)) != 0)".format(n_static + ai))
                    b.emit("            " + fail)
                    for v in ol.variants:
                        c_name = v.c_name if v.c_name is not None else v.sig_str.split("(")[0].strip().split()[-1]
                        perf_name = "_perf_{0}__{1}".format(func.name, c_name)
                        b.emit('        if (_c2py_set_attr(module, "_c2py_ol_ptr_{0}__{1}",'.format(func.name, c_name))
                        b.emit("            PyLong_FromLong({0}L)) != 0)".format(handles[perf_name]))
                        b.emit("            " + fail)
                else:
                    c_name = ol.c_name if ol.c_name is not None else ol.sig_str.split("(")[0].strip().split()[-1]
                    perf_name = "_perf_{0}__{1}".format(func.name, c_name)
                    b.emit('        if (_c2py_set_attr(module, "_c2py_ol_ptr_{0}__{1}",'.format(func.name, c_name))
                    b.emit("            PyLong_FromLong({0}L)) != 0)".format(handles[perf_name]))
                    b.emit("            " + fail)
    if has_gil:
        b.emit('        if (_c2py_set_attr(module, "_c2py_gil_release_enabled",')
        b.emit("            PyLong_FromVoidPtr(&_c2py_gil_release_enabled)) != 0)")
        b.emit("            " + fail)
        for func in mod.functions:
            if func.gil_release:
                b.emit('        if (_c2py_set_attr(module, "_c2py_gil_release_{0}",'.format(func.name))
                b.emit("            PyLong_FromVoidPtr(&_gil_release_{0})) != 0)".format(func.name))
                b.emit("            " + fail)


def _perf_counter_names(mod):
    """Ordered, de-duplicated C names of every static c2py_perf_t in a
    timing-enabled module (wrapper counter first, then its overloads)."""
    names = []
    for func in mod.functions:
        names.append("_perf_{0}".format(func.name))
        for ol in func.overloads:
            for item in ol.variants if ol.variants else [ol]:
                c_name = item.c_name if item.c_name is not None else item.sig_str.split("(")[0].strip().split()[-1]
                names.append("_perf_{0}__{1}".format(func.name, c_name))
    seen = set()
    out = []
    for n in names:
        if n not in seen:
            seen.add(n)
            out.append(n)
    return out


def _perf_handles(mod):
    """Map static perf counter C name -> index in _c2py_perf_table."""
    return dict((n, i) for i, n in enumerate(_perf_counter_names(mod)))


def _perf_active_funcs(mod):
    """Names of functions that have variant groups (and so an
    _active_perf_<f> pointer).  Their handles follow the static ones."""
    return [f.name for f in mod.functions if any(ol.variants for ol in f.overloads)]


# ---- Module support ----
def _emit_perf_accessors(b, mod):
    """Emit Python-callable C functions: _c2py_perf_read, _c2py_perf_meta,
    _c2py_perf_reset, _c2py_perf_get_enabled, _c2py_perf_set_enabled.

    Counters are addressed by a small integer handle (an index into a
    static table), never by a raw address."""
    b.emit("/* ---- Perf accessor functions (no ctypes needed) ---- */")
    b.emit("")
    names = _perf_counter_names(mod)
    active = _perf_active_funcs(mod)
    b.emit("/* Handle table: handle i < N is a static counter. */")
    b.emit("static c2py_perf_t * const _c2py_perf_table[] = {")
    for n in names:
        b.emit("    &{0},".format(n))
    b.emit("    NULL")
    b.emit("};")
    b.emit("#define C2PY_PERF_NSTATIC {0}".format(len(names)))
    if active:
        b.emit("/* Handles N.. are the currently-selected variant of a function. */")
        b.emit("static c2py_perf_t ** const _c2py_perf_active_table[] = {")
        for f in active:
            b.emit("    &_active_perf_{0},".format(f))
        b.emit("    NULL")
        b.emit("};")
    b.emit("#define C2PY_PERF_NACTIVE {0}".format(len(active)))
    b.emit("")
    b.emit("/* Range-checked handle lookup; NULL when invalid. */")
    b.emit("static c2py_perf_t*")
    b.emit("_c2py_perf_lookup(unsigned long long h) {")
    b.emit("    if (h < (unsigned long long)C2PY_PERF_NSTATIC)")
    b.emit("        return _c2py_perf_table[h];")
    if active:
        b.emit("    h -= (unsigned long long)C2PY_PERF_NSTATIC;")
        b.emit("    if (h < (unsigned long long)C2PY_PERF_NACTIVE)")
        b.emit("        return *_c2py_perf_active_table[h];")
    b.emit("    return NULL;")
    b.emit("}")
    b.emit("")
    b.emit("/* Fill a uint64 array with perf fields from the given pointer. */")
    b.emit("static PyObject*")
    b.emit("_c2py_perf_read(PyObject *self, PyObject *args) {")
    b.emit("    unsigned long long ptr_val;")
    b.emit("    c2py_perf_t *perf;")
    b.emit("    PyObject *buf_obj;")
    b.emit("    c2py_buf_pin pin;")
    b.emit("    Py_buffer *buf = &pin.buf;")
    b.emit("    (void)self;")
    b.emit("    c2py_pin_init(&pin);")
    b.emit('    if (!PyArg_ParseTuple(args, "KO", &ptr_val, &buf_obj))')
    b.emit("        return NULL;")
    b.emit("    perf = _c2py_perf_lookup(ptr_val);")
    b.emit("    if (perf == NULL) {")
    b.emit('        PyErr_SetString(PyExc_ValueError, "invalid perf handle");')
    b.emit("        return NULL;")
    b.emit("    }")
    b.emit("    if (PyObject_GetBuffer(buf_obj, buf, PyBUF_SIMPLE) != 0)")
    b.emit("        return NULL;")
    b.emit("    if (buf->len < (Py_ssize_t)(11 * sizeof(uint64_t))) {")
    b.emit("        PyBuffer_Release(buf);")
    b.emit("        PyErr_SetString(PyExc_ValueError,")
    b.emit('            "buffer too small for perf data (need 11 uint64)");')
    b.emit("        return NULL;")
    b.emit("    }")
    b.emit("    c2py_perf_extract_u64(perf, (uint64_t*)buf->buf);")
    b.emit("    PyBuffer_Release(buf);")
    b.emit("    Py_RETURN_NONE;")
    b.emit("}")
    b.emit("")
    b.emit("/* Return (variant, group_idx, variant_name=None) metadata tuple. */")
    b.emit("static PyObject*")
    b.emit("_c2py_perf_meta(PyObject *self, PyObject *args) {")
    b.emit("    unsigned long long ptr_val;")
    b.emit("    c2py_perf_t *p;")
    b.emit("    PyObject *tuple;")
    b.emit("    (void)self;")
    b.emit('    if (!PyArg_ParseTuple(args, "K", &ptr_val))')
    b.emit("        return NULL;")
    b.emit("    p = _c2py_perf_lookup(ptr_val);")
    b.emit("    if (p == NULL) {")
    b.emit('        PyErr_SetString(PyExc_ValueError, "invalid perf handle");')
    b.emit("        return NULL;")
    b.emit("    }")
    b.emit("    tuple = PyTuple_New(3);")
    b.emit("    if (!tuple) return NULL;")
    b.emit("    /* Extract to locals: nested p->variant inside PyLong_FromLong")
    b.emit("     * fails on PyPy cpyext (calling-convention issue). */")
    b.emit("    {")
    b.emit("        int _v = p->variant;")
    b.emit("        int _gi = p->group_idx;")
    b.emit("        PyTuple_SetItem(tuple, 0, PyLong_FromLong((long)_v));")
    b.emit("        PyTuple_SetItem(tuple, 1, PyLong_FromLong((long)_gi));")
    b.emit("    }")
    b.emit("    /* variant_name is diagnostic-only; return None to avoid")
    b.emit("     * Python string/unicode API.  Callers can use _variants_<name>()")
    b.emit("     * to map variant indices to names (returned as bytes). */")
    b.emit("    Py_INCREF(C2PY.none_obj);")
    b.emit("    PyTuple_SetItem(tuple, 2, C2PY.none_obj);")
    b.emit("    return tuple;")
    b.emit("}")
    b.emit("")
    b.emit("/* Reset a perf counter to initial state. */")
    b.emit("static PyObject*")
    b.emit("_c2py_perf_reset(PyObject *self, PyObject *args) {")
    b.emit("    unsigned long long ptr_val;")
    b.emit("    c2py_perf_t *perf;")
    b.emit("    (void)self;")
    b.emit('    if (!PyArg_ParseTuple(args, "K", &ptr_val))')
    b.emit("        return NULL;")
    b.emit("    perf = _c2py_perf_lookup(ptr_val);")
    b.emit("    if (perf == NULL) {")
    b.emit('        PyErr_SetString(PyExc_ValueError, "invalid perf handle");')
    b.emit("        return NULL;")
    b.emit("    }")
    b.emit("    c2py_perf_reset(perf);")
    b.emit("    Py_RETURN_NONE;")
    b.emit("}")
    b.emit("")
    b.emit("/* Read timing enabled flag (0 or 1). */")
    b.emit("static PyObject*")
    b.emit("_c2py_perf_get_enabled(PyObject *self, PyObject *args) {")
    b.emit("    (void)self;")
    b.emit('    if (!PyArg_ParseTuple(args, ""))')
    b.emit("        return NULL;")
    b.emit("    return PyLong_FromLong((long)_c2py_timing_enabled);")
    b.emit("}")
    b.emit("")
    b.emit("/* Set timing enabled flag. */")
    b.emit("static PyObject*")
    b.emit("_c2py_perf_set_enabled(PyObject *self, PyObject *args) {")
    b.emit("    int val;")
    b.emit("    (void)self;")
    b.emit('    if (!PyArg_ParseTuple(args, "i", &val))')
    b.emit("        return NULL;")
    b.emit("    _c2py_timing_enabled = val;")
    b.emit("    Py_RETURN_NONE;")
    b.emit("}")
    b.emit("")


# ---- Module support ----
def _emit_timing_decls(b, mod):
    """Emit global timing declarations: enabled flag, perf structs, tick API,
    perf accessor functions (read, meta, reset)."""
    b.emit("/* ---- Performance timing ---- */")
    b.emit("static int _c2py_timing_enabled = 1;")
    b.emit("")
    for func in mod.functions:
        b.emit("static c2py_perf_t _perf_{0};".format(func.name))
        for ol in func.overloads:
            if ol.variants:
                for v in ol.variants:
                    c_name = v.c_name if v.c_name is not None else v.sig_str.split("(")[0].strip().split()[-1]
                    b.emit("static c2py_perf_t _perf_{0}__{1};".format(func.name, c_name))
            else:
                c_name = ol.c_name if ol.c_name is not None else ol.sig_str.split("(")[0].strip().split()[-1]
                b.emit("static c2py_perf_t _perf_{0}__{1};".format(func.name, c_name))
    # Active-overload pointers (updated by resolve for variant groups)
    has_any_variants = any(any(ol.variants for ol in f.overloads) for f in mod.functions)
    if has_any_variants:
        for func in mod.functions:
            has_variants = any(ol.variants for ol in func.overloads)
            if has_variants:
                b.emit("static c2py_perf_t * _active_perf_{0} = &_perf_{0};".format(func.name))
    b.emit("")
    b.emit("/* Python-callable: return tick source frequency in Hz */")
    b.emit("static PyObject*")
    b.emit("__c2py_tick_frequency(PyObject *self, PyObject *args) {")
    b.emit("    (void)self;")
    b.emit('    if (!PyArg_ParseTuple(args, ""))')
    b.emit("        return NULL;")
    b.emit("    return PyLong_FromUnsignedLongLong(c2py_tick_frequency());")
    b.emit("}")
    b.emit("")
    b.emit("/* Python-callable: convert ticks to nanoseconds at given frequency */")
    b.emit("static PyObject*")
    b.emit("__c2py_ticks_to_ns(PyObject *self, PyObject *args) {")
    b.emit("    unsigned long long ticks, freq_hz;")
    b.emit("    (void)self;")
    b.emit('    if (!PyArg_ParseTuple(args, "KK", &ticks, &freq_hz))')
    b.emit("        return NULL;")
    b.emit("    return PyLong_FromUnsignedLongLong(")
    b.emit("        c2py_ticks_to_ns((uint64_t)ticks, (uint64_t)freq_hz));")
    b.emit("}")
    b.emit("")
    b.emit('/* Python-callable: select tick source ("clock" or "cycle").')
    b.emit(" * Returns (old_freq_hz, new_freq_hz) tuple. */")
    b.emit("static PyObject*")
    b.emit("__c2py_set_tick_source(PyObject *self, PyObject *args) {")
    b.emit("    const char *source = NULL;")
    b.emit("    uint64_t old_freq;")
    b.emit("    uint64_t new_freq;")
    b.emit("    int new_mode;")
    b.emit("    PyObject *tup;")
    b.emit("    (void)self;")
    b.emit('    if (!PyArg_ParseTuple(args, "s", &source))')
    b.emit("        return NULL;")
    b.emit("")
    b.emit("    old_freq = c2py_tick_frequency_hz;")
    b.emit("")
    b.emit('    if (source != NULL && strcmp(source, "cycle") == 0) {')
    b.emit("        new_mode = 1;")
    b.emit("        new_freq = c2py_cycle_counter_frequency_hz;")
    b.emit("        if (new_freq == 0) {")
    b.emit("            PyErr_SetString(PyExc_RuntimeError,")
    b.emit('                "cycle counter frequency not detected on this platform");')
    b.emit("            return NULL;")
    b.emit("        }")
    b.emit("    } else {")
    b.emit("        new_mode = 0;")
    b.emit("        new_freq = 1000000000ULL;")
    b.emit("    }")
    b.emit("")
    b.emit("    _c2py_use_cycle_counter = new_mode;")
    b.emit("    c2py_tick_frequency_hz = new_freq;")
    b.emit("")
    b.emit("    tup = PyTuple_New(2);")
    b.emit("    if (tup == NULL) return NULL;")
    b.emit("    PyTuple_SetItem(tup, 0, PyLong_FromUnsignedLongLong(old_freq));")
    b.emit("    PyTuple_SetItem(tup, 1, PyLong_FromUnsignedLongLong(new_freq));")
    b.emit("    return tup;")
    b.emit("}")
    b.emit("")
    # Perf accessor functions
    _emit_perf_accessors(b, mod)


# ---- Docstring generation ----
def _mod_doc(mod):
    """Build a module-level docstring.
    Returns a string with module info, or empty string if no info."""
    parts = []
    parts.append("Module: {}".format(mod.name))
    if mod.sources:
        parts.append("Source: {}".format(str(mod.sources)))
    if mod.headers:
        parts.append("Headers: {}".format(str(mod.headers)))
    if mod.constants:
        const_strs = sorted("{}={}".format(k, v) for k, v in mod.constants.items())
        parts.append("Constants: {}".format(", ".join(const_strs)))
    if mod.timing:
        parts.append("Timing: enabled")
    else:
        parts.append("Timing: no")
    if mod.free_threading:
        parts.append("Free-threading: yes (Py_MOD_GIL_NOT_USED)")
    else:
        parts.append("Free-threading: no (GIL re-enabled on 3.14t)")
    gil_funcs = [f.name for f in mod.functions if f.gil_release]
    if gil_funcs:
        parts.append("GIL release: {}".format(", ".join(gil_funcs)))
    return "\n".join(parts)


# ---- Docstring generation ----
def _doc(func):
    """Build a fully transparent docstring for a function.
    Every piece of interface info is surfaced: checks, maps, GIL, overloads, outputs.
    Returns a Python string with real newlines (escaped at C embedding point)."""
    lines = []

    # 1a. Signature line (parseable by CPython for __text_signature__)
    sig_args = ", ".join(p.name for p in func.py_params)
    lines.append("{}({})".format(func.name, sig_args) if sig_args else func.name + "()")
    lines.append("--")
    lines.append("")

    # 1b. Full annotated signature
    py_args = []
    for p in func.py_params:
        arg = "{}: {}".format(p.name, p.pytype)
        if p.default is not None:
            arg += " = {}".format(p.default)
        py_args.append(arg)
    lines.append("{}({}) -> {}".format(func.name, ", ".join(py_args), func.return_type))

    # 2. User doc
    if func.doc:
        lines.append("")
        lines.append(func.doc)

    # 3. Parameters section
    if func.py_params:
        lines.append("")
        lines.append("Parameters")
        lines.append("----------")
        planes = getattr(func, "planes", None) or {}
        for p in func.py_params:
            if p.name in planes:
                lines.append("{} : {} or {}-tuple of 1D buffers".format(p.name, p.pytype, planes[p.name]))
            else:
                lines.append("{} : {}".format(p.name, p.pytype))
            param_info = _derive_param_info(p.name, func.checks, func.overloads)
            if param_info:
                for info in param_info:
                    lines.append("    " + info)
            if func.params and p.name in func.params:
                lines.append("    " + func.params[p.name])

    # 4. Checks section
    if func.checks:
        lines.append("")
        lines.append("Checks")
        lines.append("------")
        for chk in func.checks:
            lines.append("  " + _expr_to_source(chk) + "  [ValueError]")

    # 5. GIL state (only show when released, to avoid noise)
    if func.gil_release:
        lines.append("")
        lines.append("GIL: released")

    # 5b. Alias checking (only show when disabled, to avoid noise)
    if not getattr(func, "check_aliasing", True):
        lines.append("")
        lines.append("Aliasing checks: disabled (caller guarantees no overlap)")

    # 6. Overloads section
    has_overloads = func.overloads and any(ol.sig_str or ol.variants for ol in func.overloads)
    if has_overloads:
        lines.append("")
        lines.append("Overloads")
        lines.append("---------")
        for ol in func.overloads:
            if ol.variants:
                header = "Group"
                if ol.group_name:
                    header += " " + ol.group_name
                if ol.when_expr:
                    header += " (When: {})".format(_expr_to_source(ol.when_expr))
                lines.append("  " + header)
                if ol.doc:
                    lines.append("    " + ol.doc)
                # Map is shared by all variants in the group
                lines.extend(_overload_map_lines(ol, "    "))
                for v in ol.variants:
                    lines.append("    {} -> {}".format(v.name, v.sig_str))
                    if v.when_expr:
                        lines.append("      When: {}".format(_expr_to_source(v.when_expr)))
                    if v.doc:
                        lines.append("      " + v.doc)
                    v_out = getattr(v, "outputs", {}) or {}
                    if v_out:
                        out_strs = sorted("{} ({})".format(k, ctype) for k, ctype in v_out.items())
                        lines.append("      Outputs: " + ", ".join(out_strs))
            else:
                sig = ol.sig_str
                if ol.when_expr:
                    lines.append("  {} (When: {})".format(sig, _expr_to_source(ol.when_expr)))
                else:
                    lines.append("  " + sig)
                if ol.doc:
                    lines.append("    " + ol.doc)
                lines.extend(_overload_map_lines(ol, "    "))

    # 7. Default raise
    if func.default_raise:
        lines.append("")
        if ":" in func.default_raise:
            exc_type, msg = func.default_raise.split(":", 1)
            lines.append("{}: {}".format(exc_type.strip(), msg.strip()))
        else:
            lines.append(func.default_raise)

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Module init
# ---------------------------------------------------------------------------
