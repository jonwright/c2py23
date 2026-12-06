"""Unit tests for parser and generator bug fixes from referee reports.

Tests: B1 (VARARGS wrapper signature), B3 (unmatched paren), B4 (L/l format mapping),
P4 (coerce warning), P5 (trailing newline), INT_MAX overflow check present,
+ coverage gaps: empty expand, default_raise, optional int=0 (falsy),
outputs + GIL release order, keyword argument rejection.
"""

from __future__ import print_function

import sys
import os
import tempfile
import warnings

# Add project root to path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from c2py23.parser import load_c2py, _parse_c_sig, _FORMAT_TO_CTYPE, _C_TYPES_INT
from c2py23.parser import ModuleDef, FuncDef, PyParam, CParam, COverload, CVariant, parse_expr, from_c2py_dict
from c2py23.generator import generate, _doc, _expr_to_source


def _pass():
    print("PASS: %s" % sys._getframe(1).f_code.co_name.replace("test_", ""))


def test_B1_varargs_wrapper_no_kwargs():
    """B1: VARARGS wrapper must NOT declare a 'kwargs' parameter.
    The signature must be (PyObject *self, PyObject *args) -- two parameters,
    not three, because the function address is cast to PyCFunction which takes
    exactly two parameters. A 3-param function through a 2-param pointer is UB."""
    mod = ModuleDef(
        name="b1test",
        sources=["test.c"],
        headers=[],
        functions=[
            FuncDef(
                name="f",
                py_params=[PyParam("x", "float", None)],
                return_type="void",
                checks=[],
                overloads=[
                    COverload(
                        sig_str="void do_f(double x)",
                        params=[CParam("x", "double", "double", False, False)],
                        return_type="void",
                        map_exprs={},
                        when_expr=None,
                    )
                ],
                default_raise=None,
                doc=None,
                gil_release=False,
            )
        ],
        constants={},
        timing=False,
        free_threading=False,
    )
    code = generate(mod)

    varargs_line = None
    for line in code.split("\n"):
        if "_wrapper(PyObject" in line:
            varargs_line = line
            break

    assert varargs_line is not None, "Must emit a VARARGS wrapper"
    assert "kwargs" not in varargs_line, "VARARGS wrapper must not have kwargs param (UB): %s" % varargs_line
    assert "PyObject *self, PyObject *args" in varargs_line, (
        "VARARGS wrapper must have exactly 2 params, got: %s" % varargs_line
    )
    _pass()


def test_B3_unmatched_paren_raises():
    """B3: Unmatched '(' in C signature must raise ValueError, not silently
    produce an empty param list."""
    try:
        _parse_c_sig("func(", "test")
        assert False, "Should have raised"
    except ValueError as e:
        msg = str(e)
        assert "Unmatched '('" in msg, "Expected 'Unmatched ('' in error, got: %s" % msg
    _pass()


def test_B3_proper_paren_matching():
    """Verify paren matching uses a balanced-paren loop, not rfind.
    After the fix, a C signature with `->` return type suffix and a
    function with no trailing `)` should still parse correctly
    (the old rfind-based after_paren would match the wrong paren)."""
    name, params, ret = _parse_c_sig("func(int n, int m) -> int", "test")
    assert name == "func", "Expected func, got %s" % name
    assert len(params) == 2, "Expected 2 params, got %d" % len(params)
    assert ret == "int", "Expected int return type, got %s" % ret
    _pass()


def test_B4_L_format_char_in_C_TYPES_INT():
    """B4: 'l'/'L' are platform-sized and handled in _expr_to_c
    with a sizeof(long) itemsize check, not via _FORMAT_TO_CTYPE."""
    # 'l' and 'L' are platform-sized -- sizeof(long) differs LP64 vs LLP64.
    # _expr_to_c generates a runtime itemsize check instead of a static mapping.
    for ch in ("l", "L"):
        assert ch not in _FORMAT_TO_CTYPE, "'%s' should not be in _FORMAT_TO_CTYPE (handled by _expr_to_c)" % ch

    # Verify the codegen produces sizeof(long) check for format 'l'/'L'
    from c2py23.parser import Compare, StrLit, Attr, Var, _expr_to_c

    arr = Var("arr")
    for ch in ("l", "L"):
        tree = Compare(Attr(arr, "format"), "==", StrLit(ch))
        c_code = _expr_to_c(tree, [arr], [], None)
        assert "sizeof(long)" in c_code, "_expr_to_c('%s') must include sizeof(long): %s" % (ch, c_code)

    # Fixed-width formats still map via _FORMAT_TO_CTYPE
    assert "i" in _FORMAT_TO_CTYPE
    assert "I" in _FORMAT_TO_CTYPE
    _pass()


def test_P4_coerce_warning_format():
    """P4: Coerce warning message must not have swapped format arguments.
    The warning must clearly state the value, type, and file context."""
    import io

    # Capture warnings
    buf = io.StringIO() if sys.version_info[0] >= 3 else io.BytesIO()

    from c2py23.parser import _coerce_expr_value

    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        result = _coerce_expr_value(0, "map", "test.c2py")
        assert isinstance(result, str), "Should coerce int to str"
        assert len(w) == 1, "Expected 1 warning, got %d" % len(w)
        msg = str(w[0].message)
        # The message must contain the file path and must NOT contain the broken
        # '0: int' pattern (which was the bug)
        assert "test.c2py" in msg, "Warning must mention file path"
        assert "0: int" not in msg, "Warning must not contain the swapped-arg bug pattern"
        assert "map" in msg, "Warning must mention the context (map)"

    _pass()


def test_P5_trailing_newline():
    """P5: Generated C source must end with a single newline character."""
    mod = ModuleDef(
        name="testmod",
        sources=["test.c"],
        headers=[],
        functions=[
            FuncDef(
                name="f",
                py_params=[PyParam("arr", "buffer", None)],
                return_type="void",
                checks=[],
                overloads=[
                    COverload(
                        sig_str="void do_f(float *arr, int n)",
                        params=[
                            CParam("arr", "float *", "float", True, True),
                            CParam("n", "int", "int", False, False),
                        ],
                        return_type="void",
                        map_exprs={
                            "arr": parse_expr("arr.ptr"),
                            "n": parse_expr("arr.n"),
                        },
                        when_expr=None,
                    )
                ],
                default_raise=None,
                doc=None,
                gil_release=False,
            )
        ],
        constants={},
        timing=False,
        free_threading=False,
    )
    code = generate(mod)
    assert code.endswith("\n"), "Generated C must end with a newline"
    assert not code.endswith("\n\n"), "Generated C must end with exactly one newline"
    _pass()


def test_INT_MAX_check_in_generated_code():
    """INT_MAX overflow guard must be present when int param maps from .n."""
    n_expr = parse_expr("arr.n")

    mod = ModuleDef(
        name="intcheck",
        sources=["test.c"],
        headers=[],
        functions=[
            FuncDef(
                name="process",
                py_params=[PyParam("arr", "buffer", None)],
                return_type="void",
                checks=[],
                overloads=[
                    COverload(
                        sig_str="void process(float *arr, int n)",
                        params=[
                            CParam("arr", "const float *", "float", True, True),
                            CParam("n", "int", "int", False, False),
                        ],
                        return_type="void",
                        map_exprs={"arr": parse_expr("arr.ptr"), "n": n_expr},
                        when_expr=None,
                    )
                ],
                default_raise=None,
                doc=None,
                gil_release=False,
            )
        ],
        constants={},
        timing=False,
        free_threading=False,
    )
    code = generate(mod)
    # Must contain the INT_MAX guard
    assert "INT_MAX" in code, "Generated code must include INT_MAX overflow guard"
    assert "arr.n out of range for C int n" in code, "Generated code must have overflow error message"
    _pass()


def _module_for_map(py_params, sig_str, params, map_exprs):
    """Return generated C for one function with a single overload."""
    mod = ModuleDef(
        name="rangecheck",
        sources=["test.c"],
        headers=[],
        functions=[
            FuncDef(
                name="proc",
                py_params=py_params,
                return_type="void",
                checks=[],
                overloads=[
                    COverload(
                        sig_str=sig_str,
                        params=params,
                        return_type="void",
                        map_exprs=dict((k, parse_expr(v)) for k, v in map_exprs.items()),
                        when_expr=None,
                    )
                ],
                default_raise=None,
                doc=None,
                gil_release=False,
            )
        ],
        constants={},
        timing=False,
        free_threading=False,
    )
    return generate(mod)


def test_INT_MAX_check_absent_for_literal_and_ndim():
    """No range check when the int receiver gets a literal or .ndim."""
    for src in ("7", "arr.ndim", "arr.ndim + 1"):
        code = _module_for_map(
            [PyParam("arr", "buffer", None)],
            "void proc(float *arr, int count)",
            [
                CParam("arr", "const float *", "float", True, True),
                CParam("count", "int", "int", False, False),
            ],
            {"arr": "arr.ptr", "count": src},
        )
        assert "out of range for C" not in code, "no range check expected for count = {0}".format(src)
    _pass()


def test_range_check_on_derived_expressions():
    """shape[i], arithmetic on .len and scalar ints are range-checked for int receivers."""
    for src in ("arr.shape[0]", "arr.len / 4", "arr.n - 1", "count", "count * 2"):
        code = _module_for_map(
            [PyParam("arr", "buffer", None), PyParam("count", "int", None)],
            "void proc(float *arr, int n)",
            [
                CParam("arr", "const float *", "float", True, True),
                CParam("n", "int", "int", False, False),
            ],
            {"arr": "arr.ptr", "n": src},
        )
        assert "out of range for C int n" in code, "range check expected for n = {0}".format(src)
    _pass()


def test_scalar_int_held_as_long_long():
    """Scalar ints are read with PyLong_AsLongLong and reach an int64_t receiver unchecked."""
    code = _module_for_map(
        [PyParam("arr", "buffer", None), PyParam("offset", "int", None)],
        "void proc(float *arr, int64_t offset)",
        [
            CParam("arr", "const float *", "float", True, True),
            CParam("offset", "int64_t", "int64_t", False, False),
        ],
        {"arr": "arr.ptr", "offset": "offset"},
    )
    assert "long long c_offset" in code
    assert "PyLong_AsLongLong" in code
    assert "PyLong_AsLong(" not in code
    assert "out of range" not in code
    assert "(int64_t)(c_offset)" in code
    _pass()


def _module_for_receiver(base_type, ctype):
    """Return generated C for a single .len-derived scalar receiver of `ctype`."""
    n_expr = parse_expr("buf.len")
    mod = ModuleDef(
        name="widthcheck",
        sources=["test.c"],
        headers=[],
        functions=[
            FuncDef(
                name="process",
                py_params=[PyParam("buf", "buffer", None)],
                return_type="void",
                checks=[],
                overloads=[
                    COverload(
                        sig_str="void process(char *buf, {0} n)".format(ctype),
                        params=[
                            CParam("buf", "char *", "char", True, True),
                            CParam("n", ctype, base_type, False, False),
                        ],
                        return_type="void",
                        map_exprs={"buf": parse_expr("buf.ptr"), "n": n_expr},
                        when_expr=None,
                    )
                ],
                default_raise=None,
                doc=None,
                gil_release=False,
            )
        ],
        constants={},
        timing=False,
        free_threading=False,
    )
    return generate(mod)


def test_INT_MAX_guard_narrow_receivers():
    """Narrow C receivers are range-checked against their own bounds."""
    for ctype, lo, hi in [
        ("int", "INT_MIN", "INT_MAX"),
        ("int8_t", "-128", "127"),
        ("int16_t", "-32768", "32767"),
        ("int32_t", "INT_MIN", "INT_MAX"),
        ("uint8_t", "0", "255"),
        ("uint16_t", "0", "65535"),
        ("uint32_t", "0", "4294967295"),
        ("char", "CHAR_MIN", "CHAR_MAX"),
    ]:
        code = _module_for_receiver(ctype, ctype)
        assert "< (long long){0} ||".format(lo) in code, "<{0}> lower bound".format(ctype)
        assert "> (long long){0})".format(hi) in code, "<{0}> upper bound".format(ctype)
        assert "buf.len out of range for C {0} n".format(ctype) in code, "<{0}> error message".format(ctype)
    _pass()


def test_INT_MAX_guard_dropped_for_wide_receivers():
    """int64_t holds every long long: cast only, no range check."""
    code = _module_for_receiver("int64_t", "int64_t")
    assert "out of range" not in code, "wide <int64_t> must NOT emit a range check"
    assert "(int64_t)(" in code, "wide <int64_t> should still cast to its type"
    _pass()


def test_round_trip_check_for_pointer_width_receivers():
    """size_t/intptr_t/ptrdiff_t/uint64_t get a limit-macro-free round-trip check.

    These hold every Py_ssize_t, but a long long scalar can exceed a 32-bit
    pointer-width receiver, and a negative value must not wrap into an
    unsigned one.
    """
    for ctype, cond in [
        (
            "size_t",
            "if ((long long)(info_buf->len) < 0 || "
            "(unsigned long long)(size_t)(info_buf->len) != (unsigned long long)(info_buf->len)) {",
        ),
        ("uint64_t", "if ((long long)(info_buf->len) < 0) {"),
    ]:
        code = _module_for_receiver(ctype, ctype)
        assert cond in code, "<{0}> round-trip check".format(ctype)
        assert "buf.len out of range for C {0} n".format(ctype) in code, "<{0}> error message".format(ctype)
        assert "({0})(".format(ctype) in code, "<{0}> should still cast to its type".format(ctype)
    for ctype in ("intptr_t", "ptrdiff_t"):
        # A Py_ssize_t expression always fits: no dead check.
        code = _module_for_receiver(ctype, ctype)
        assert "out of range" not in code, "<{0}> from buf.len needs no check".format(ctype)
        # A long long scalar may not (32-bit builds).
        code = _module_for_map(
            [PyParam("arr", "buffer", None), PyParam("offset", "int", None)],
            "void proc(float *arr, {0} offset)".format(ctype),
            [
                CParam("arr", "const float *", "float", True, True),
                CParam("offset", ctype, ctype, False, False),
            ],
            {"arr": "arr.ptr", "offset": "offset + 1"},
        )
        arith = "c2py_add_ll(c_offset, 1, &_c2py_ovf)"
        cond = "if ((long long)({0})({1}) != (long long)({1})) {{".format(ctype, arith)
        assert cond in code, "<{0}> round-trip check on scalar".format(ctype)
        assert "offset + 1 out of range for C {0} offset".format(ctype) in code
    _pass()


def test_empty_expand():
    """expand with zero-length list: should produce no functions, no crash."""
    from c2py23.parser import _expand_func_template, _parse_func

    raw_func = {
        "py_sig": "sum_a(arr: buffer) -> int",
        "c_overloads": [
            {
                "sig": "int sum_a(const int *arr, int n)",
                "map": {"arr": "arr.ptr", "n": "arr.n"},
            }
        ],
        "expand": {"SUFFIX": [], "TYPE": []},
    }
    expanded = _expand_func_template(raw_func, "test.c2py")
    assert expanded == [], "Empty expand must produce empty list, got %s" % expanded
    _pass()


def test_default_raise_valid():
    """default_raise with a known exception type must generate correct C code."""
    from c2py23.parser import parse_expr

    mod = ModuleDef(
        name="defraise",
        sources=["test.c"],
        headers=[],
        functions=[
            FuncDef(
                name="f",
                py_params=[PyParam("arr", "buffer", None)],
                return_type="void",
                checks=[],
                overloads=[
                    COverload(
                        sig_str="void do_f(float *arr, int n)",
                        params=[
                            CParam("arr", "float *", "float", True, True),
                            CParam("n", "int", "int", False, False),
                        ],
                        return_type="void",
                        map_exprs={
                            "arr": parse_expr("arr.ptr"),
                            "n": parse_expr("arr.n"),
                        },
                        when_expr=parse_expr("arr.format == 'f'"),
                    )
                ],
                default_raise="ValueError: no matching overload",
                doc=None,
                gil_release=False,
            )
        ],
        constants={},
        timing=False,
        free_threading=False,
    )
    code = generate(mod)
    assert "PyExc_ValueError" in code, "default_raise must emit PyExc_ValueError"
    assert "no matching overload" in code, "default_raise message must appear in generated C"
    _pass()


def test_default_raise_typeerror():
    """default_raise with TypeError must emit PyExc_TypeError."""
    from c2py23.parser import parse_expr

    mod = ModuleDef(
        name="defraise_te",
        sources=["test.c"],
        headers=[],
        functions=[
            FuncDef(
                name="f",
                py_params=[PyParam("arr", "buffer", None)],
                return_type="void",
                checks=[],
                overloads=[
                    COverload(
                        sig_str="void do_f(float *arr, int n)",
                        params=[
                            CParam("arr", "float *", "float", True, True),
                            CParam("n", "int", "int", False, False),
                        ],
                        return_type="void",
                        map_exprs={
                            "arr": parse_expr("arr.ptr"),
                            "n": parse_expr("arr.n"),
                        },
                        when_expr=parse_expr("arr.format == 'f'"),
                    )
                ],
                default_raise="TypeError: expected float buffer",
                doc=None,
                gil_release=False,
            )
        ],
        constants={},
        timing=False,
        free_threading=False,
    )
    code = generate(mod)
    assert "PyExc_TypeError" in code, "default_raise must emit PyExc_TypeError"
    assert "expected float buffer" in code, "default_raise message must appear in generated C"
    _pass()


def test_optional_int_default_zero():
    """Optional int param with default 0: must not be mistaken for 'no default' (falsy edge case)."""
    from c2py23.parser import PyParam, _parse_py_sig

    name, params, ret = _parse_py_sig("f(arr: buffer, flags: int = 0) -> void", "test.c2py")
    assert len(params) == 2
    assert params[1].default == 0, "default=0 must be stored as int 0, got %s" % repr(params[1].default)
    assert params[1].default is not None, "default=0 must not be conflated with None"

    from c2py23.parser import parse_expr

    mod = ModuleDef(
        name="optzero",
        sources=["test.c"],
        headers=[],
        functions=[
            FuncDef(
                name="f",
                py_params=[PyParam("arr", "buffer", None), PyParam("flags", "int", 0)],
                return_type="void",
                checks=[],
                overloads=[
                    COverload(
                        sig_str="void do_f(float *arr, int n, int flags)",
                        params=[
                            CParam("arr", "float *", "float", True, True),
                            CParam("n", "int", "int", False, False),
                            CParam("flags", "int", "int", False, False),
                        ],
                        return_type="void",
                        map_exprs={
                            "arr": parse_expr("arr.ptr"),
                            "n": parse_expr("arr.n"),
                            "flags": parse_expr("flags"),
                        },
                        when_expr=None,
                    )
                ],
                default_raise=None,
                doc=None,
                gil_release=False,
            )
        ],
        constants={},
        timing=False,
        free_threading=False,
    )
    code = generate(mod)
    # Verify default=0 appears in the C code for local var initialization
    assert "long long c_flags = 0;" in code, (
        "Optional int=0 must emit 'long long c_flags = 0;', got: %s" % code[code.find("c_flags") :][:50]
        if "c_flags" in code
        else "no c_flags"
    )
    _pass()


def test_outputs_with_gil_release():
    """GIL restore must happen before output tuple construction (outputs + gil_release combined)."""
    from c2py23.parser import parse_expr

    ol = COverload(
        sig_str="int get_min_max(const float *arr, int n, float *minv, float *maxv)",
        params=[
            CParam("arr", "const float *", "float", True, True),
            CParam("n", "int", "int", False, False),
            CParam("minv", "float *", "float", False, False),
            CParam("maxv", "float *", "float", False, False),
        ],
        return_type="int",
        map_exprs={"arr": parse_expr("arr.ptr"), "n": parse_expr("arr.n")},
        when_expr=None,
        outputs={"minv": "float", "maxv": "float"},
    )

    mod = ModuleDef(
        name="outgil",
        sources=["test.c"],
        headers=[],
        functions=[
            FuncDef(
                name="stats",
                py_params=[PyParam("arr", "buffer", None)],
                return_type="void",
                checks=[],
                overloads=[ol],
                default_raise=None,
                doc=None,
                gil_release=True,
            )
        ],
        constants={},
        timing=False,
        free_threading=False,
    )
    code = generate(mod)
    # GIL restore must appear before output tuple construction
    restore_pos = code.find("PyEval_RestoreThread")
    tuple_pos = code.find("PyTuple_New")

    if restore_pos >= 0 and tuple_pos >= 0:
        assert restore_pos < tuple_pos, "PyEval_RestoreThread (pos %d) must come before PyTuple_New (pos %d)" % (
            restore_pos,
            tuple_pos,
        )
    # And the gil_release flag should be emitted
    assert "_c2py_gil_release_enabled" in code, "GIL release must emit module-level flag"
    _pass()


def test_keyword_argument_rejection():
    """METH_VARARGS without METH_KEYWORDS must reject keyword arguments."""
    from c2py23.parser import parse_expr

    mod = ModuleDef(
        name="nokw",
        sources=["test.c"],
        headers=[],
        functions=[
            FuncDef(
                name="f",
                py_params=[PyParam("arr", "buffer", None), PyParam("n", "int", None)],
                return_type="void",
                checks=[],
                overloads=[
                    COverload(
                        sig_str="void do_f(float *arr, int n)",
                        params=[
                            CParam("arr", "float *", "float", True, True),
                            CParam("n", "int", "int", False, False),
                        ],
                        return_type="void",
                        map_exprs={"arr": parse_expr("arr.ptr"), "n": parse_expr("n")},
                        when_expr=None,
                    )
                ],
                default_raise=None,
                doc=None,
                gil_release=False,
            )
        ],
        constants={},
        timing=False,
        free_threading=False,
    )
    code = generate(mod)
    # Must NOT have METH_KEYWORDS on any method def
    assert "METH_KEYWORDS" not in code, "METH_VARARGS functions must not use METH_KEYWORDS"
    assert "METH_VARARGS" in code, "Function must use METH_VARARGS flag"
    _pass()


def test_docstring_verification():
    """Verify every interface file's fields appear in the generated docstring."""
    import glob as glob_mod

    cases_dir = os.path.join(os.path.dirname(__file__), "cases")

    # Find .c files with embedded C2PY_BEGIN blocks
    interface_files = []
    for cf in glob_mod.glob(os.path.join(cases_dir, "*", "*.c")):
        if cf.endswith("_wrapper.c"):
            continue
        with open(cf) as f:
            if "C2PY_BEGIN" in f.read():
                interface_files.append(cf)
    # Also .c2py files (legacy or external examples)
    interface_files.extend(glob_mod.glob(os.path.join(cases_dir, "*", "*.c2py")))
    assert interface_files, "No interface files found in cases/"

    for c2py_path in sorted(interface_files):
        mod = load_c2py(c2py_path)
        for func in mod.functions:
            doc = _doc(func)

            # Verify function name in docstring
            assert func.name in doc, "%s: missing func name" % func.name

            # Verify every param name in docstring
            for p in func.py_params:
                assert p.name in doc, "%s: missing param '%s'" % (func.name, p.name)

            # Verify user doc string
            if func.doc:
                assert func.doc in doc, "%s: missing doc text" % func.name

            # Verify params descriptions
            if func.params:
                for pname, pdesc in func.params.items():
                    assert pdesc in doc, "%s: missing param desc for '%s'" % (
                        func.name,
                        pname,
                    )

            # Verify every check expression in docstring
            for chk in func.checks:
                chk_str = _expr_to_source(chk)
                assert chk_str in doc, "%s: missing check '%s'" % (func.name, chk_str)

            # Verify GIL state (only shown when released)
            if func.gil_release:
                assert "GIL: released" in doc, "%s: missing GIL released" % func.name

            # Verify overloads
            for ol in func.overloads:
                if ol.sig_str:
                    assert ol.sig_str in doc, "%s: missing flat overload sig" % func.name
                if ol.when_expr:
                    when_str = _expr_to_source(ol.when_expr)
                    assert when_str in doc, "%s: missing overload when" % func.name
                # Verify map expressions for this overload
                for cp_name, expr in ol.map_exprs.items():
                    expr_src = _expr_to_source(expr)
                    assert expr_src in doc, "%s: missing map '%s'" % (
                        func.name,
                        expr_src,
                    )
                if ol.variants:
                    for v in ol.variants:
                        assert v.sig_str in doc, "%s: missing variant sig" % func.name
                        assert v.name in doc, "%s: missing variant name" % func.name
                        if v.when_expr:
                            when_str = _expr_to_source(v.when_expr)
                            assert when_str in doc, "%s: missing variant when" % func.name
                        if v.doc:
                            assert v.doc in doc, "%s: missing variant doc" % func.name

            # Verify default raise
            if func.default_raise:
                assert func.default_raise in doc, "%s: missing default_raise" % func.name

    _pass()


def test_A_int64_output_tuple():
    """A: int64_t output must emit NULL check + PyTuple_SetItem in multi-output path."""
    from c2py23.parser import parse_expr

    # Use two outputs to trigger the multi-output tuple path (n > 1)
    ol = COverload(
        sig_str="int64_t compute(int64_t *val, double *avg)",
        params=[
            CParam("val", "int64_t *", "int64_t", False, False),
            CParam("avg", "double *", "double", False, False),
        ],
        return_type="int64_t",
        map_exprs={},
        when_expr=None,
        outputs={"val": "int64_t", "avg": "double"},
    )
    mod = ModuleDef(
        name="int64out",
        sources=["test.c"],
        headers=[],
        functions=[
            FuncDef(
                name="compute",
                py_params=[PyParam("x", "buffer", None)],
                return_type="void",
                checks=[],
                overloads=[ol],
                default_raise=None,
                doc=None,
                gil_release=False,
            )
        ],
        constants={},
        timing=False,
        free_threading=False,
    )
    code = generate(mod)
    assert "PyLong_FromLongLong" in code, "int64_t must use FromLongLong"
    # Multi-output path (single output still uses tuple for outputs:)
    assert "PyTuple_SetItem(_c2py_tup, 0, _c2py_obj0)" in code, "int64_t output must have PyTuple_SetItem"
    assert "if (_c2py_obj0 == NULL)" in code, "int64_t output must have NULL check"
    assert "Py_DECREF(_c2py_tup)" in code, "int64_t output must have error cleanup"
    _pass()


def test_D_anchored_c_param_re():
    """D: _C_PARAM_RE must reject trailing junk after param name."""
    from c2py23.parser import _parse_c_params

    # Valid params must still work
    params = _parse_c_params("int x, double *y")
    assert len(params) == 2
    assert params[0].name == "x"
    assert params[1].name == "y"

    # Trailing junk must raise ValueError
    try:
        _parse_c_params("int x garbage")
        assert False, "Expected ValueError for trailing junk"
    except ValueError:
        pass

    # Array-like suffix is now valid (array dimension notation)
    params = _parse_c_params("double *ptr[]")
    assert len(params) == 1
    assert params[0].name == "ptr"
    assert params[0].array_dims == [None]  # empty []

    _pass()


def test_array_dims_auto_checks():
    """Array dimension notation must derive correct auto-checks."""
    from c2py23.parser import _derive_array_checks, _parse_c_params

    # gv[][3]: variable rows, 3 cols -> slow_axis==0, ndim==2, shape[1]==3
    checks = _derive_array_checks("gv", [None, "3"])
    assert "gv.slow_axis == 0" in checks
    assert "gv.ndim == 2" in checks
    assert "gv.shape[1] == 3" in checks
    assert len(checks) == 3

    # ubi[3][3]: fixed 3x3
    checks = _derive_array_checks("ubi", ["3", "3"])
    assert "ubi.slow_axis == 0" in checks
    assert "ubi.ndim == 2" in checks
    assert "ubi.shape[0] == 3" in checks
    assert "ubi.shape[1] == 3" in checks
    assert len(checks) == 4  # slow_axis, ndim, shape[0], shape[1]

    # arr[][][5]: 3D, innermost fixed
    checks = _derive_array_checks("arr", [None, None, "5"])
    assert "arr.slow_axis == 0" in checks
    assert "arr.ndim == 3" in checks
    assert "arr.shape[2] == 5" in checks
    assert len(checks) == 3

    # arr[]: 1D variable
    checks = _derive_array_checks("arr", [None])
    assert "arr.slow_axis == 0" in checks
    assert "arr.ndim == 2" not in checks  # 1D, no ndim constraint
    assert len(checks) == 1

    # arr[5]: 1D fixed -> shape[0] == 5, no ndim check
    checks = _derive_array_checks("arr", ["5"])
    assert "arr.slow_axis == 0" in checks
    assert "arr.shape[0] == 5" in checks
    assert "arr.ndim == 2" not in checks
    assert len(checks) == 2

    _pass()


def test_restrict_array_param():
    """C99 restrict in array notation is normalized to an unspecified dim.

    gv[restrict][3] must parse to dims [None, '3'] with restrict=True, and
    the auto-checks must never reference 'restrict' (it is a qualifier, not
    a size).
    """
    from c2py23.parser import _parse_c_params, _derive_array_checks
    from c2py23.generator import _make_decl_string

    params = _parse_c_params("const double vec[restrict][3], double mods[restrict], ptrdiff_t n")
    assert len(params) == 3
    assert params[0].array_dims == [None, "3"]
    assert params[0].restrict is True
    assert params[1].array_dims == [None]
    assert params[1].restrict is True
    assert params[2].restrict is False

    # Auto-checks derive from the normalized dims: no '== restrict'
    checks = _derive_array_checks("vec", [None, "3"])
    assert "vec.slow_axis == 0" in checks
    assert "vec.ndim == 2" in checks
    assert "vec.shape[1] == 3" in checks
    assert not any("restrict" in c for c in checks)

    # Extern declaration uses the portable pointer-restrict form
    decl = _make_decl_string("void", "vnorm", params)
    assert "const double (*restrict vec)[3]" in decl, decl
    assert "double *restrict mods" in decl, decl
    assert "[restrict]" not in decl, "must not emit MSVC-incompatible [restrict]"

    # restrict is only valid in the first (outermost) bracket
    try:
        _parse_c_params("double bad[3][restrict]")
        assert False, "Expected ValueError for restrict in non-first bracket"
    except ValueError:
        pass

    _pass()


def test_generated_wrapper_deterministic_and_versioned():
    """Generated wrappers are byte-identical across runs and carry the
    c2py23 version so a committed wrapper can be traced to its generator
    (drift detection; see jonwright/c2ImageD11#34).
    """
    from c2py23 import __version__

    here = os.path.dirname(os.path.abspath(__file__))
    mod = load_c2py(os.path.join(here, "cases", "transform", "transform.c2py"))
    code1 = generate(mod)
    code2 = generate(mod)
    assert code1 == code2, "generate() output must be deterministic across runs"

    first = code1.split("\n")[0]
    assert "Generated by c2py23 v%s" % __version__ in first, first
    assert "do not edit by hand" in first

    # alias checks gather buffers writables-first, in sorted name order
    marker = "c2py_ptr_info *_c2py_ov[] ="
    idx = code1.find(marker)
    assert idx != -1
    first_check = code1[idx:].split("\n")[0]
    assert "&info_out, &info_points" in first_check, (
        "alias buffers must be sorted (writables first), got: %s" % first_check
    )

    _pass()


def test_array_1d_fixed_extern_decl():
    """#19: 1D fixed-dim params must emit 'double t[3]' not 'double (*t)'."""
    from c2py23.parser import FuncDef, PyParam, CParam
    from c2py23.parser import COverload, ModuleDef, load_c2py
    from c2py23.generator import generate

    mod = ModuleDef(
        name="test_1d_fixed_extern",
        sources=["dummy.c"],
        headers=[],
        functions=[
            FuncDef(
                name="sum_fixed",
                py_params=[PyParam("data", "buffer", None)],
                return_type="float",
                checks=[],
                overloads=[
                    COverload(
                        sig_str="float sum_fixed(const float arr[5])",
                        params=[CParam("arr", "const float *", "float", True, True, ["5"])],
                        return_type="float",
                        map_exprs={},
                        when_expr=None,
                        name="sum_fixed",
                        group_name=None,
                        variants=None,
                        c_name="sum_fixed",
                    )
                ],
                default_raise=None,
                doc=None,
                gil_release=False,
            )
        ],
        constants={},
        timing=False,
        free_threading=False,
    )
    code = generate(mod)

    # Must have correct array notation in extern declaration
    assert (
        "extern float sum_fixed(const float arr[5]);" in code
    ), "1D fixed array param must emit array notation, got:\n%s" % "\n".join(
        l for l in code.split("\n") if "extern" in l
    )

    # Must NOT have pointer-to-scalar form
    assert "(*arr)" not in code, "1D fixed array param must NOT emit pointer-to-scalar (*arr)"

    _pass()


def test_array_1d_unbounded_extern_decl():
    """#20: 1D unbounded params must emit 'double omega[]' not 'double omega[None]'."""
    from c2py23.parser import CParam, FuncDef, PyParam
    from c2py23.parser import COverload, ModuleDef
    from c2py23.generator import generate

    mod = ModuleDef(
        name="test_1d_unbounded",
        sources=["dummy.c"],
        headers=[],
        functions=[
            FuncDef(
                name="compute_geometry",
                py_params=[PyParam("data", "buffer", None)],
                return_type="void",
                checks=[],
                overloads=[
                    COverload(
                        sig_str="void compute_geometry(const double xlylzl[][3], const double omega[])",
                        params=[
                            CParam(
                                "xlylzl",
                                "const double (*)[3]",
                                "double",
                                True,
                                True,
                                [None, "3"],
                            ),
                            CParam("omega", "const double *", "double", True, True, [None]),
                        ],
                        return_type="void",
                        map_exprs={},
                        when_expr=None,
                        name="compute_geometry",
                        group_name=None,
                        variants=None,
                        c_name="compute_geometry",
                    )
                ],
                default_raise=None,
                doc=None,
                gil_release=False,
            )
        ],
        constants={},
        timing=False,
        free_threading=False,
    )
    code = generate(mod)

    # Must have correct array notation for unbounded 1D
    assert "const double omega[]" in code, "1D unbounded array must emit 'omega[]', got:\n%s" % "\n".join(
        l for l in code.split("\n") if "omega" in l
    )

    # Must NOT have [None] leaked from Python
    assert "[None]" not in code, "Generated C code must not contain Python None literal"

    _pass()


def test_array_dims_dedup_with_user_checks():
    """Auto-checks must not duplicate user-written checks."""
    from c2py23.parser import load_c2py
    import os

    # The existing array_sig.c has sum_1d_fixed with user check
    # "data.format == 'd'" and auto-generated checks from arr[5].
    # This test verifies no duplicate check expressions.
    c2py_path = os.path.join(os.path.dirname(__file__), "cases", "array_sig", "array_sig.c2py")
    mod = load_c2py(c2py_path)
    for func in mod.functions:
        expr_strings = set(str(c) for c in func.checks)
        user_count = sum(1 for c in func.checks)
        assert len(expr_strings) == user_count, "Duplicate checks in '%s': %d unique but %d total" % (
            func.name,
            len(expr_strings),
            user_count,
        )

    _pass()


def test_array_dims_variant_sigs():
    """Variant sigs with array dims must generate auto-checks."""
    from c2py23.parser import parse_expr, FuncDef, PyParam, CParam
    from c2py23.parser import COverload, CVariant, ModuleDef, load_c2py
    from c2py23.generator import generate

    # Build a module with variant sigs using array dims, going through
    # the full parse pipeline via an inline dict.
    import ast

    raw = ast.literal_eval("""{
    "module": "test_arr",
    "source": ["dummy.c"],
    "headers": [],
    "functions": [
      {"py_sig": "process(data: buffer) -> void",
       "checks": [
         "data.format == 'f'"
       ],
       "c_overloads": [
         {"when": "data.format == 'f'",
          "map": {"arr": "data.ptr", "n": "data.shape[0]"},
          "group": "float",
          "variants": [
            {"sig": "void proc_sse(const double arr[][3], int n)",
             "when": "true"},
            {"sig": "void proc_scalar(const double arr[][3], int n)"}
          ]}
       ],
       "default_raise": "TypeError: unsupported format"}
    ]}""")
    # Use the internal parse function directly
    from c2py23.parser import _expand_func_template

    funcs = _expand_func_template(raw["functions"][0], "<string>")
    for func in funcs:
        assert len(func.checks) >= 4, (
            "Variant sig array dims should generate >= 3 auto-checks (plus user 'format' check), "
            "got %d for '%s': %s" % (len(func.checks), func.name, func.checks)
        )
    _pass()


def _fallback_group_module(variant_a, variant_b):
    """Build a minimal module dict with one group of two unconditional variants.

    variant_a/variant_b are extra per-variant keys merged into the two
    "proc_a"/"proc_b" variant dicts, e.g. {"fallback": True}.
    """
    a = dict({"sig": "void proc_a(const float *p, int n)"}, **variant_a)
    b = dict({"sig": "void proc_b(const float *p, int n)"}, **variant_b)
    return {
        "module": "test_fallback",
        "source": ["dummy.c"],
        "headers": [],
        "functions": [
            {
                "py_sig": "proc(buf: buffer) -> void",
                "checks": ["buf.format == 'f'"],
                "c_overloads": [
                    {
                        "when": "buf.format == 'f'",
                        "map": {"p": "buf.ptr", "n": "buf.n"},
                        "group": "g",
                        "variants": [a, b],
                    }
                ],
            }
        ],
    }


def _resolve_body(code, func_name, gi):
    """Extract the body of _resolve_<func_name>_<gi>() from generated C."""
    marker = "static void _resolve_{0}_{1}(void) {{".format(func_name, gi)
    start = code.index(marker) + len(marker)
    end = code.index("\n}\n", start)
    return code[start:end]


def test_fallback_disambiguates_ambiguous_group():
    """fallback: true must win over declaration order for the auto-resolve base case."""
    raw = _fallback_group_module({"default": True}, {"fallback": True})
    code = generate(from_c2py_dict(raw))
    body = _resolve_body(code, "proc", 0)
    assert '_var_proc_0 = 1; _vname_proc_0 = "proc_b";' in body, (
        "fallback: true variant (proc_b, declared last but marked fallback) must win: %s" % body
    )
    assert "_var_proc_0 = 0;" not in body, "proc_a must not be picked as fallback: %s" % body
    _pass()


def test_fallback_single_unconditional_wins_regardless_of_order():
    """A lone unconditional default:true variant must be the static fallback even when
    a later when:-guarded default:true variant is declared after it -- the resolve
    fallback must not depend on declaration order relative to guarded variants."""
    raw = _fallback_group_module({}, {"when": "c2py_amd64_avx512f"})
    code = generate(from_c2py_dict(raw))
    body = _resolve_body(code, "proc", 0)
    assert '_var_proc_0 = 0; _vname_proc_0 = "proc_a";' in body, (
        "the unconditional variant (proc_a) must be the static fallback regardless "
        "of order relative to the when:-guarded proc_b: %s" % body
    )
    _pass()


def test_fallback_ambiguous_without_marker_raises():
    """Two unconditional default:true variants with no fallback marker must raise at parse
    time (from_c2py_dict), not just at generate() -- this is the exact silent-misresolution
    bug from bug_variant.md, and callers who only parse (e.g. harvester.py) must see it too."""
    raw = _fallback_group_module({"default": True}, {})
    try:
        from_c2py_dict(raw)
        assert False, "Expected ValueError for ambiguous unconditional default:true variants"
    except ValueError as e:
        msg = str(e)
        assert "proc_a" in msg and "proc_b" in msg, "Error should name both candidates: %s" % msg
        assert "fallback" in msg, "Error should point to the fallback: true fix: %s" % msg
    _pass()


def test_fallback_singleton_enforced():
    """At most one variant per group may be marked fallback: true, checked at parse time."""
    raw = _fallback_group_module({"fallback": True}, {"fallback": True})
    try:
        from_c2py_dict(raw)
        assert False, "Expected ValueError for two variants both marked fallback: true"
    except ValueError as e:
        assert "proc_a" in str(e) and "proc_b" in str(e), "Error should name both candidates: %s" % e
    _pass()


def test_fallback_zero_unconditional_raises():
    """A group where every default:true variant is when:-guarded (no plain fallback at
    all) must raise at parse time -- there would be no safe choice if none of the when:
    conditions match at runtime."""
    raw = _fallback_group_module({"when": "c2py_amd64_avx512f"}, {"when": "c2py_amd64_avx2"})
    try:
        from_c2py_dict(raw)
        assert False, "Expected ValueError for a group with zero unconditional variants"
    except ValueError as e:
        assert "unconditional" in str(e), "Error should explain the missing plain fallback: %s" % e
    _pass()


def test_fallback_rejects_when_condition():
    """fallback: true must be unconditional -- combining it with when: is a parse-time error."""
    raw = _fallback_group_module({"when": "true", "fallback": True}, {})
    try:
        from_c2py_dict(raw)
        assert False, "Expected ValueError for fallback: true combined with when:"
    except ValueError as e:
        assert "fallback" in str(e) and "when" in str(e), "Error should mention the conflict: %s" % e
    _pass()


def test_fallback_rejects_default_false():
    """fallback: true combined with default: false is contradictory and must raise at parse time."""
    raw = _fallback_group_module({"default": False, "fallback": True}, {})
    try:
        from_c2py_dict(raw)
        assert False, "Expected ValueError for fallback: true combined with default: false"
    except ValueError as e:
        assert "fallback" in str(e) and "default" in str(e), "Error should mention the conflict: %s" % e
    _pass()


def _variant_group_module(variants):
    """Build a ModuleDef with one grouped-variant overload directly (bypassing
    parser.py entirely), to test generate()'s own defensive validation."""
    return ModuleDef(
        name="gentest",
        sources=["test.c"],
        headers=[],
        functions=[
            FuncDef(
                name="f",
                py_params=[],
                return_type="void",
                checks=[],
                overloads=[
                    COverload(
                        sig_str=None,
                        params=None,
                        return_type=None,
                        map_exprs={},
                        when_expr=None,
                        variants=variants,
                    )
                ],
                default_raise=None,
                doc=None,
                gil_release=False,
            )
        ],
        constants={},
        timing=False,
        free_threading=False,
    )


def _variant(name, when_expr=None, default=True, fallback=False):
    return CVariant(name, "void %s(void)" % name, [], "void", when_expr, default=default, fallback=fallback)


def test_generator_defensive_check_zero_unconditional():
    """generate() must still raise a clear ValueError (not a bare StopIteration, and
    not silently picking a wrong variant) for an invalid variant group built
    programmatically, bypassing parser.py's own validation entirely."""
    mod = _variant_group_module(
        [_variant("va", when_expr=parse_expr("true")), _variant("vb", when_expr=parse_expr("true"))]
    )
    try:
        generate(mod)
        assert False, "Expected ValueError for zero unconditional variants"
    except ValueError as e:
        assert "unconditional" in str(e), "Error should explain the missing plain fallback: %s" % e
    _pass()


def test_generator_defensive_check_ambiguous_unconditional():
    """Same as above, for two unconditional variants with no fallback: true marker."""
    mod = _variant_group_module([_variant("va"), _variant("vb")])
    try:
        generate(mod)
        assert False, "Expected ValueError for ambiguous unconditional variants"
    except ValueError as e:
        assert "va" in str(e) and "vb" in str(e), "Error should name both candidates: %s" % e
    _pass()


def test_E_unsupported_return_type():
    """E: Parser must reject return types the generator cannot emit."""
    from c2py23.parser import _parse_c_sig

    # Supported types still work
    name, params, ret = _parse_c_sig("double norm(const double *a, int n)", "test")
    assert ret == "double"

    # Unsupported types raise ValueError
    for sig in [
        "uint32_t crc32(const uint8_t *data)",
        "char get_char(void)",
        "int64_t compute(void)",
    ]:
        try:
            _parse_c_sig(sig, "test")
            assert False, "Expected ValueError for '%s'" % sig
        except ValueError as e:
            assert "Unsupported return type" in str(e) or "unsupported" in str(e).lower(), (
                "Error should mention unsupported type, got: %s" % e
            )

    _pass()


def test_G_expression_escape_handling():
    """G: Expression parser must handle backslash escapes in strings."""
    from c2py23.parser import parse_expr, StrLit

    # Newline escape in a simple string expression (a == b is Compare, not String)
    # Test a standalone string expression
    expr = parse_expr('"hello\\nworld"')
    assert expr is not None
    assert isinstance(expr, StrLit), "String expression should produce StrLit node"
    # The string value should contain actual newline, not literal \n
    assert expr.value == "hello\nworld", "Backslash-n should decode to \\n, got: %r" % expr.value

    # Tab escape
    expr = parse_expr('"col1\\tcol2"')
    assert isinstance(expr, StrLit)
    assert expr.value == "col1\tcol2", "Backslash-t should decode to tab, got: %r" % expr.value

    # Literal backslash
    expr = parse_expr('"path\\\\to\\\\file"')
    assert isinstance(expr, StrLit)
    assert expr.value == "path\\to\\file", "Double backslash should decode to one backslash, got: %r" % expr.value

    # Embedded quote
    expr = parse_expr('"hello\\"world\\""')
    assert isinstance(expr, StrLit)
    assert expr.value == 'hello"world"', "Backslash-quote should decode to quote, got: %r" % expr.value

    _pass()


def test_H_template_expand_non_string():
    """H: Template expansion must reject non-string values."""
    from c2py23.parser import load_c2py
    import tempfile
    import os

    # Create a minimal .c2py file with non-string template expansion
    # 42 loaded as Python int, not a string
    content = (
        '{"module": "testmod",\n'
        ' "source": ["test.c"],\n'
        ' "functions": [\n'
        '   {"expand": {"VAL": [42]},\n'
        '    "py_sig": "fill(arr: buffer) -> void",\n'
        '    "c_overloads": [\n'
        '     {"sig": "fill_${VAL}(float *arr, int n, float value)",\n'
        '      "map": {"arr": "arr.ptr", "n": "arr.n"}}]}]\n'
        "}"
    )
    with tempfile.NamedTemporaryFile(mode="w", suffix=".c2py", delete=False) as f:
        fname = f.name
        f.write(content)
    try:
        load_c2py(fname)
        assert False, "Expected ValueError for non-string expansion value"
    except ValueError as e:
        assert "string" in str(e).lower(), "Error must mention 'string', got: %s" % e
    except TypeError as e:
        assert False, "Expected ValueError, got TypeError: %s" % e
    finally:
        os.unlink(fname)

    _pass()


def test_I_unsupported_return_error_message():
    """I: Parser should give specific error for unsupported return types."""
    from c2py23.parser import _parse_c_sig

    # Multi-word types
    try:
        _parse_c_sig("unsigned int func(void)", "test")
        assert False, "Expected ValueError"
    except ValueError as e:
        msg = str(e)
        assert "unsigned int" in msg or "multi-word" in msg, "Error should mention the type, got: %s" % msg

    # Unknown types
    try:
        _parse_c_sig("size_t func(void)", "test")
        assert False, "Expected ValueError"
    except ValueError as e:
        msg = str(e)
        assert "size_t" in msg or "Unsupported" in msg, "Error should mention the type, got: %s" % msg

    _pass()


def test_checker_catches_broken_int64():
    """Verify the C invariant checker catches the original int64_t bug pattern."""
    from c2py23.invariant_checker import verify_c_invariants as _verify_c_invariants

    # Simulate the broken pattern: missing NULL check + PyTuple_SetItem
    bad_code = """
static PyObject*
_broken_impl(Py_buffer *buf)
{
    {
        double _out_val = 42.0;
        PyObject *_c2py_tup = PyTuple_New(1);
        if (_c2py_tup == NULL) return NULL;
        PyObject *_c2py_obj0 = PyLong_FromLongLong((long long)_out_val);
        return _c2py_tup;
    }
}
"""
    try:
        _verify_c_invariants(bad_code)
        assert False, "Checker should have raised ValueError"
    except ValueError as e:
        assert "_c2py_obj0" in str(e), "Checker should mention the broken object, got: %s" % e

    # Verify correct pattern passes
    good_code = """
static PyObject*
_good_impl(Py_buffer *buf)
{
    {
        double _out_val = 42.0;
        PyObject *_c2py_tup = PyTuple_New(1);
        if (_c2py_tup == NULL) return NULL;
        PyObject *_c2py_obj0 = PyLong_FromLongLong((long long)_out_val);
        if (_c2py_obj0 == NULL) {
            Py_DECREF(_c2py_tup);
            return NULL;
        }
        PyTuple_SetItem(_c2py_tup, 0, _c2py_obj0);
        return _c2py_tup;
    }
}
"""
    # Should not raise
    _verify_c_invariants(good_code)

    _pass()


def test_float_default_args():
    """Verify float literals parse as default arg values: 3.14, 1.6e-7, 2.7E+16."""
    from c2py23.parser import _parse_py_sig, load_c2py
    import tempfile, os

    c2py_src = (
        '{"module": "_ftest",\n'
        ' "source": ["dummy.c"],\n'
        ' "functions": [\n'
        '  {"py_sig": "scale(data: buffer, factor: float = 3.14) -> void",\n'
        '   "c_overloads": [\n'
        '    {"sig": "scale(const double *data, intptr_t n, double factor) -> void",\n'
        '     "map": {"data": "data.ptr", "n": "data.n", "factor": "factor"}}]},\n'
        '  {"py_sig": "exp_decay(data: buffer, rate: float = 1.6e-7) -> void",\n'
        '   "c_overloads": [\n'
        '    {"sig": "decay(const double *data, intptr_t n, double rate) -> void",\n'
        '     "map": {"data": "data.ptr", "n": "data.n", "rate": "rate"}}]},\n'
        '  {"py_sig": "scale_big(data: buffer, factor: float = 2.7E+16) -> void",\n'
        '   "c_overloads": [\n'
        '    {"sig": "scale_big(const double *data, intptr_t n, double factor) -> void",\n'
        '     "map": {"data": "data.ptr", "n": "data.n", "factor": "factor"}}]}]\n'
        "}"
    )

    tmpf = tempfile.NamedTemporaryFile(suffix=".c2py", mode="w", delete=False)
    tmpf.write(c2py_src)
    tmpf.close()
    try:
        mod = load_c2py(tmpf.name)
    finally:
        os.unlink(tmpf.name)

    f_scale = mod.functions[0]
    f_decay = mod.functions[1]
    f_big = mod.functions[2]

    p_scale = f_scale.py_params[1]
    p_decay = f_decay.py_params[1]
    p_big = f_big.py_params[1]

    assert p_scale.default == 3.14, "default not 3.14, got %s" % p_scale.default
    assert p_decay.default == 1.6e-7, "default not 1.6e-7, got %s" % p_decay.default
    assert p_big.default == 2.7e16, "default not 2.7e16, got %s" % p_big.default

    assert isinstance(p_scale.default, float)
    assert isinstance(p_decay.default, float)
    assert isinstance(p_big.default, float)

    # Verify float literals in when: expressions
    from c2py23.parser import parse_expr
    from c2py23.parser import FloatLit

    e = parse_expr("3.14")
    assert isinstance(e, FloatLit), "expected FloatLit, got %s" % type(e).__name__
    assert e.value == 3.14, "got %s" % e.value

    e = parse_expr("1.6e-7")
    assert isinstance(e, FloatLit), "expected FloatLit, got %s" % type(e).__name__
    assert abs(e.value - 1.6e-7) < 1e-20

    e = parse_expr("2.7E+16")
    assert isinstance(e, FloatLit), "expected FloatLit, got %s" % type(e).__name__
    assert abs(e.value - 2.7e16) < 1e5

    _pass()


def test_return_types_allowed():
    """Verify void/int/float/double are valid return types; others need outputs:."""
    from c2py23.parser import _parse_c_sig

    # Direct returns: only void, int, float, double
    for ctype, ok in [("void", True), ("int", True), ("float", True), ("double", True)]:
        name, params, ret = _parse_c_sig("%s func(const double *a)" % ctype, "<test>")
        assert ret == ctype

    # Other C types must use outputs:
    for ctype in (
        "int8_t",
        "uint8_t",
        "int16_t",
        "uint16_t",
        "int32_t",
        "uint32_t",
        "int64_t",
        "uint64_t",
        "char",
        "intptr_t",
        "size_t",
    ):
        try:
            name, params, ret = _parse_c_sig("%s func(const double *a)" % ctype, "<test>")
            assert False, "should have rejected %s" % ctype
        except ValueError as e:
            assert "outputs:" in str(e), "expected outputs: hint, got: %s" % e

    _pass()


def test_python_dict_format():
    """Test parsing a Python dict."""
    from c2py23.parser import from_c2py_dict

    # A complete interface as a Python dict
    iface = {
        "module": "test_dict",
        "source": ["test_dict.c"],
        "headers": ["test.h"],
        "constants": {"MAX_N": 1000},
        "timing": True,
        "free_threading": False,
        "functions": [
            {
                "py_sig": "process(a: buffer) -> int",
                "doc": "Process a buffer",
                "checks": ["a.format == 'd'", "a.n > 0"],
                "c_overloads": [
                    {
                        "sig": "process_f64(const double *a, intptr_t n) -> int",
                        "map": {"a": "a.ptr", "n": "a.n"},
                        "when": "a.format == 'd'",
                    }
                ],
                "default_raise": "TypeError: expected double buffer",
            },
            {
                "py_sig": "set_threshold(val: float) -> void",
                "c_overloads": [
                    {
                        "sig": "set_threshold_c(double val) -> void",
                        "map": {"val": "val"},
                    }
                ],
            },
        ],
    }

    # Parse via from_c2py_dict
    mod = from_c2py_dict(iface, "test_dict")
    assert mod.name == "test_dict"
    assert mod.sources == ["test_dict.c"]
    assert mod.headers == ["test.h"]
    assert mod.constants == {"MAX_N": 1000}
    assert mod.timing is True
    assert mod.free_threading is False
    assert len(mod.functions) == 2
    assert mod.functions[0].name == "process"
    assert mod.functions[0].checks is not None
    assert len(mod.functions[0].checks) == 2
    assert len(mod.functions[0].overloads) == 1
    assert len(mod.functions[1].overloads) == 1
    assert mod.functions[0].doc == "Process a buffer"

    # Verify the module can generate a wrapper
    from c2py23.generator import generate

    code = generate(mod)
    assert len(code) > 0, "Generated wrapper should not be empty"

    _pass()


def test_dict_equivalence():
    """Verify all .c2py files (Python dict format) load without error."""
    from c2py23.parser import load_c2py
    import os, glob

    _script_dir = os.path.dirname(os.path.abspath(__file__))
    cases_dir = os.path.join(_script_dir, "cases")
    c2py_files = glob.glob(os.path.join(cases_dir, "*", "*.c2py"))

    assert len(c2py_files) > 0, "No .c2py files found"
    errors = []
    for c2py_path in sorted(c2py_files):
        try:
            load_c2py(c2py_path)
        except Exception as e:
            errors.append("%s: %s" % (os.path.relpath(c2py_path, cases_dir), e))

    if errors:
        raise AssertionError("\n".join(errors))
    print("PASS: dict format load (%d files)" % len(c2py_files))


def test_expr_to_source_precedence():
    """Verify _expr_to_source emits minimal precedence-preserving parentheses."""
    from c2py23.parser import parse_expr

    cases = [
        ("a and b and c", "a and b and c"),
        ("a or b or c", "a or b or c"),
        ("(a or b) and c", "(a or b) and c"),
        ("a and (b or c)", "a and (b or c)"),
        ("a == 1 and b == 2 and (c == 3 or d == 4)", "a == 1 and b == 2 and (c == 3 or d == 4)"),
        ("x.n == 3 * s.n", "x.n == 3 * s.n"),
        ("(a + b) * c", "(a + b) * c"),
        ("a - b - c", "a - b - c"),
        ("a - (b - c)", "a - (b - c)"),
        ("a / (b * c)", "a / (b * c)"),
        ("not (a and b)", "not (a and b)"),
        ("not a == 1", "not a == 1"),
        ("-1", "-1"),
        ("-(a + b)", "-(a + b)"),
        ("-(-x)", "-(-x)"),
    ]
    for src, expected in cases:
        ast = parse_expr(src)
        rendered = _expr_to_source(ast)
        assert rendered == expected, "Expected %r for %r, got %r" % (expected, src, rendered)
        assert parse_expr(rendered) == ast, "AST round-trip mismatch for %r -> %r" % (src, rendered)
    _pass()


if __name__ == "__main__":
    results = []
    for name in sorted(globals()):
        if name.startswith("test_"):
            try:
                globals()[name]()
                results.append(("PASS", name))
            except Exception as e:
                results.append(("FAIL", name + ": " + str(e)))
                import traceback

                traceback.print_exc()

    passed = sum(1 for r, _ in results if r == "PASS")
    total = len(results)
    print("\nResults: %d/%d passed" % (passed, total))
    sys.exit(0 if passed == total else 1)
