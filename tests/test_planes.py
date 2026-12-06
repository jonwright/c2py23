"""Tests for multi-plane SoA buffers (issue #116).

Covers:
  - K-tuples (and namedtuple subclasses) of contiguous 1D buffers
  - Outer-strided / inner-contiguous 2D slices (C-order and F-order)
  - Dense AoS and SoA 2D buffers
  - Mixed AoS/SoA input/output dispatch, 6-tuple outputs, grouped variants
  - Restrict / no-overlap checks (intra-tuple, outer-strided, cross-argument)
  - Alignment, dtype, length, dimensionality, and list-rejection diagnostics
  - Parser validation errors for invalid 'planes:' specs

Python 2.7 - 3.15 compatible.
"""

from __future__ import print_function

import collections
import ctypes
import os
import sys

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_PROJECT = os.path.dirname(_HERE)
sys.path.insert(0, _PROJECT)
sys.path.insert(0, os.path.join(_HERE, "cases", "planes"))

import planesmod
from c2py23.parser import from_c2py_dict

IS_PY3 = sys.version_info[0] >= 3


def _require_numpy():
    return pytest.importorskip("numpy")


def _darr(vals):
    return (ctypes.c_double * len(vals))(*vals)


def _farr(vals):
    return (ctypes.c_float * len(vals))(*vals)


def _i64arr(vals):
    return (ctypes.c_int64 * len(vals))(*vals)


def _identity_ubi():
    return _darr([1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0])


def _expected_score(ubi_list, xs, ys, zs, tol):
    count = 0
    for x, y, z in zip(xs, ys, zs):
        h = ubi_list[0] * x + ubi_list[1] * y + ubi_list[2] * z
        if abs(h - round(h)) <= tol:
            count += 1
    return count


# ---------------------------------------------------------------------------
# Core ctypes / memoryview tests (no numpy dependency)
# ---------------------------------------------------------------------------


def test_tuple_score_f64_and_f32():
    ubi = _identity_ubi()
    ubi_list = [1.0, 0.0, 0.0]

    for n in (0, 1, 3, 100):
        xs = [float(i) if i % 2 == 0 else float(i) + 0.5 for i in range(n)]
        ys = [float(i) * 0.25 for i in range(n)]
        zs = [float(i) * -0.5 for i in range(n)]
        exp = _expected_score(ubi_list, xs, ys, zs, 0.1)

        gx = _darr(xs)
        gy = _darr(ys)
        gz = _darr(zs)
        assert planesmod.score_vec(ubi, (gx, gy, gz), 0.1) == exp

        fx = _farr(xs)
        fy = _farr(ys)
        fz = _farr(zs)
        assert planesmod.score_vec(ubi, (fx, fy, fz), 0.1) == exp


def test_namedtuple_accepted():
    Vec3 = collections.namedtuple("Vec3", ["x", "y", "z"])
    ubi = _identity_ubi()
    gv = Vec3(_darr([1.0, 2.5, 3.0]), _darr([0.1, 0.2, 0.3]), _darr([0.4, 0.5, 0.6]))
    assert planesmod.score_vec(ubi, gv, 0.05) == 2
    assert planesmod.which_path(gv) == 2


def test_tuple_length_3_dispatches_to_soa():
    gx = _darr([1.0, 2.0, 3.0])
    gy = _darr([4.0, 5.0, 6.0])
    gz = _darr([7.0, 8.0, 9.0])
    assert planesmod.which_path((gx, gy, gz)) == 2


def test_tuple_transform_and_geom6():
    xs = [1.0, 2.0, 3.0, 4.0]
    ys = [10.0, 20.0, 30.0, 40.0]
    zs = [100.0, 200.0, 300.0, 400.0]
    gx, gy, gz = _darr(xs), _darr(ys), _darr(zs)
    ox, oy, oz = _darr([0.0] * 4), _darr([0.0] * 4), _darr([0.0] * 4)

    planesmod.transform_vec((gx, gy, gz), (ox, oy, oz))
    assert list(ox) == [x + 1.0 for x in xs]
    assert list(oy) == [y * 2.0 for y in ys]
    assert list(oz) == [z + 3.0 for z in zs]

    o = [_darr([0.0] * 4) for _ in range(6)]
    planesmod.geom6((gx, gy, gz), tuple(o))
    assert list(o[0]) == [x + y for x, y in zip(xs, ys)]
    assert list(o[1]) == [y + z for y, z in zip(ys, zs)]
    assert list(o[2]) == [z + x for z, x in zip(zs, xs)]
    assert list(o[3]) == [x - y for x, y in zip(xs, ys)]
    assert list(o[4]) == [y - z for y, z in zip(ys, zs)]
    assert list(o[5]) == [z - x for z, x in zip(zs, xs)]


def test_memoryview_2d_aos_and_soa():
    if not IS_PY3:
        return
    # (4, 3) AoS via memoryview
    raw = _darr([1.0, 10.0, 100.0, 2.0, 20.0, 200.0, 3.0, 30.0, 300.0, 4.0, 40.0, 400.0])
    aos_mv = memoryview(raw).cast("B").cast("d", [4, 3])
    assert planesmod.which_path(aos_mv) == 1

    # AoS in -> SoA tuple out
    ox, oy, oz = _darr([0.0] * 4), _darr([0.0] * 4), _darr([0.0] * 4)
    planesmod.transform_vec(aos_mv, (ox, oy, oz))
    assert list(ox) == [2.0, 3.0, 4.0, 5.0]
    assert list(oy) == [20.0, 40.0, 60.0, 80.0]
    assert list(oz) == [103.0, 203.0, 303.0, 403.0]

    # SoA tuple in -> AoS memoryview out
    out_raw = _darr([0.0] * 12)
    out_mv = memoryview(out_raw).cast("B").cast("d", [4, 3])
    planesmod.transform_vec((ox, oy, oz), out_mv)
    assert list(out_raw)[:3] == [3.0, 40.0, 106.0]

    # (3, 4) C-order SoA via memoryview -> dispatches to SoA (which_path == 2)
    soa_raw = _darr([1.0, 2.0, 3.0, 4.0, 10.0, 20.0, 30.0, 40.0, 100.0, 200.0, 300.0, 400.0])
    soa_mv = memoryview(soa_raw).cast("B").cast("d", [3, 4])
    assert planesmod.which_path(soa_mv) == 2


def test_grouped_variants_and_docstring():
    gx = _darr([1.0, 2.0, 3.0, 4.0])
    gy = _darr([0.5, 0.5, 0.5, 0.5])
    gz = _darr([10.0, 20.0, 30.0, 40.0])
    assert abs(planesmod.sum3_soa((gx, gy, gz)) - 112.0) < 1e-12

    vnames = planesmod._variants_sum3_soa()
    assert b"sum3_soa_unroll" in vnames
    assert b"sum3_soa_scalar" in vnames
    planesmod._rebind_sum3_soa("sum3_soa_unroll")
    try:
        assert abs(planesmod.sum3_soa((gx, gy, gz)) - 112.0) < 1e-12
    finally:
        planesmod._rebind_sum3_soa(None)

    assert "3-tuple of 1D buffers" in planesmod.score_vec.__doc__


def test_tuple_error_paths_no_numpy():
    ubi = _identity_ubi()
    gx = _darr([1.0, 2.0, 3.0])
    gy = _darr([4.0, 5.0, 6.0])
    gz = _darr([7.0, 8.0, 9.0])

    # Lists rejected with TypeError
    with pytest.raises(TypeError):
        planesmod.score_vec(ubi, [gx, gy, gz], 0.1)

    # Wrong tuple length
    with pytest.raises(ValueError, match="3-tuple"):
        planesmod.score_vec(ubi, (gx, gy), 0.1)
    with pytest.raises(ValueError, match="3-tuple"):
        planesmod.score_vec(ubi, (gx, gy, gz, gx), 0.1)

    # Non-buffer element in tuple
    with pytest.raises(TypeError):
        planesmod.score_vec(ubi, (gx, 12345, gz), 0.1)

    # Length mismatch in tuple (element 1)
    short = _darr([1.0, 2.0])
    with pytest.raises(ValueError, match=r"arg 'gv'\[1\].*length mismatch"):
        planesmod.score_vec(ubi, (gx, short, gz), 0.1)

    # Dtype mismatch in tuple (element 2)
    f32 = _farr([1.0, 2.0, 3.0])
    with pytest.raises(ValueError, match=r"arg 'gv'\[2\].*format mismatch"):
        planesmod.score_vec(ubi, (gx, gy, f32), 0.1)

    # Unsupported dtype at decode time (int64) -> TypeError naming arg 'gv'
    i64x = _i64arr([1, 2, 3])
    i64y = _i64arr([4, 5, 6])
    i64z = _i64arr([7, 8, 9])
    with pytest.raises(TypeError, match=r"argument 2 \(gv\)"):
        planesmod.score_vec(ubi, (i64x, i64y, i64z), 0.1)

    # 2D element inside tuple rejected
    if IS_PY3:
        mv2d = memoryview(_darr([1.0, 2.0, 3.0, 4.0])).cast("B").cast("d", [2, 2])
        with pytest.raises(ValueError, match=r"arg 'gv'\[1\].*1D buffer"):
            planesmod.score_vec(ubi, (gx, mv2d, gz), 0.1)

        # Read-only buffer in writable tuple rejected
        ro = memoryview(b"\x00" * 24).cast("d")
        with pytest.raises((TypeError, ValueError, BufferError)):
            planesmod.transform_vec((gx, gy, gz), (ro, _darr([0.0] * 3), _darr([0.0] * 3)))

    # Writable intra-tuple aliasing rejected: (a, a, b)
    a = _darr([0.0] * 3)
    b = _darr([0.0] * 3)
    with pytest.raises(ValueError, match="aliasing"):
        planesmod.transform_vec((gx, gy, gz), (a, a, b))

    # Read-only intra-tuple aliasing allowed: (gx, gx, gz)
    ox, oy, oz = _darr([0.0] * 3), _darr([0.0] * 3), _darr([0.0] * 3)
    planesmod.transform_vec((gx, gx, gz), (ox, oy, oz))
    assert list(ox) == [2.0, 3.0, 4.0]
    assert list(oy) == [2.0, 4.0, 6.0]


# ---------------------------------------------------------------------------
# NumPy tests (dense, F-order, outer-strided 2D slices, overlap, alignment)
# ---------------------------------------------------------------------------


def test_numpy_dense_aos_and_soa_dispatch():
    np = _require_numpy()
    ubi = np.eye(3, dtype=np.float64)

    # Dense (n, 3) C-order -> AoS
    aos_c = np.array([[1.0, 0.2, 0.3], [2.5, 0.4, 0.5], [3.0, 0.6, 0.7], [4.5, 0.8, 0.9]], dtype=np.float64)
    assert planesmod.which_path(aos_c) == 1
    assert planesmod.score_vec(ubi, aos_c, 0.1) == 2

    # Dense (3, n) F-order (aos_c.T) -> AoS (fast_dim == 3)
    aos_f = aos_c.T
    assert aos_f.flags["F_CONTIGUOUS"]
    assert planesmod.which_path(aos_f) == 1
    assert planesmod.score_vec(ubi, aos_f, 0.1) == 2

    # Dense (3, n) C-order -> SoA
    soa_c = np.ascontiguousarray(aos_c.T)
    assert planesmod.which_path(soa_c) == 2
    assert planesmod.score_vec(ubi, soa_c, 0.1) == 2

    # Dense (n, 3) F-order (soa_c.T) -> SoA
    soa_f = soa_c.T
    assert soa_f.flags["F_CONTIGUOUS"]
    assert planesmod.which_path(soa_f) == 2
    assert planesmod.score_vec(ubi, soa_f, 0.1) == 2

    # Dense (3, 3) C-order -> AoS; (3,) tuple -> SoA
    sq = np.eye(3, dtype=np.float64)
    assert planesmod.which_path(sq) == 1
    assert planesmod.which_path((sq[0], sq[1], sq[2])) == 2

    # Float32 variants
    aos_32 = aos_c.astype(np.float32)
    soa_32 = soa_c.astype(np.float32)
    assert planesmod.score_vec(ubi, aos_32, 0.1) == 2
    assert planesmod.score_vec(ubi, soa_32, 0.1) == 2
    assert planesmod.score_vec(ubi, (soa_32[0], soa_32[1], soa_32[2]), 0.1) == 2


def test_numpy_outer_strided_slices():
    np = _require_numpy()
    ubi = np.eye(3, dtype=np.float64)

    big_c = np.zeros((3, 50), dtype=np.float64)
    big_c[0, :5] = [1.0, 2.5, 3.0, 4.5, 5.0]
    big_c[1, :5] = [0.2, 0.4, 0.6, 0.8, 1.0]
    big_c[2, :5] = [10.0, 20.0, 30.0, 40.0, 50.0]

    # Outer-strided C slice: shape (3, 5), strides (400, 8)
    sl_c = big_c[:, :5]
    assert not sl_c.flags["C_CONTIGUOUS"] and not sl_c.flags["F_CONTIGUOUS"]
    assert planesmod.which_path(sl_c) == 2
    assert planesmod.score_vec(ubi, sl_c, 0.1) == 3

    # Outer-strided (3, 3) slice MUST go to SoA (not AoS!)
    sl_33 = big_c[:, :3]
    assert planesmod.which_path(sl_33) == 2
    assert planesmod.score_vec(ubi, sl_33, 0.1) == 2

    # Outer-strided F slice: shape (5, 3), strides (8, 400)
    big_f = np.asfortranarray(big_c.T)
    sl_f = big_f[:5, :]
    assert not sl_f.flags["C_CONTIGUOUS"] and not sl_f.flags["F_CONTIGUOUS"]
    assert planesmod.which_path(sl_f) == 2
    assert planesmod.score_vec(ubi, sl_f, 0.1) == 3

    # Length-1 and length-0 outer-strided slices
    assert planesmod.which_path(big_c[:, :1]) == 2
    assert planesmod.score_vec(ubi, big_c[:, :1], 0.1) == 1
    assert planesmod.which_path(big_f[:1, :]) == 2
    assert planesmod.score_vec(ubi, big_f[:1, :], 0.1) == 1
    assert planesmod.which_path(big_c[:, :0]) == 2
    assert planesmod.score_vec(ubi, big_c[:, :0], 0.1) == 0
    # (0, 3) has len == 0 so it is vacuously dense C-order with fast_dim == 3 (AoS, 0 pts),
    # and also accepted by SoA-only overloads (sum3_soa) with plane_n == 0.
    assert planesmod.which_path(big_f[:0, :]) == 1
    assert planesmod.score_vec(ubi, big_f[:0, :], 0.1) == 0
    assert planesmod.sum3_soa(big_f[:0, :]) == 0.0

    # Writable outer-strided slice output (C and F)
    out_c = np.zeros((3, 50), dtype=np.float64)
    planesmod.transform_vec(sl_c, out_c[:, :5])
    assert np.allclose(out_c[0, :5], sl_c[0] + 1.0)
    assert np.allclose(out_c[1, :5], sl_c[1] * 2.0)
    assert np.allclose(out_c[2, :5], sl_c[2] + 3.0)
    assert np.all(out_c[:, 5:] == 0.0)

    out_f = np.zeros((50, 3), dtype=np.float64, order="F")
    planesmod.transform_vec(sl_f, out_f[:5, :])
    assert np.allclose(out_f[:5, :].T, out_c[:, :5])


def test_numpy_signed_stride_broadcast_and_overlap():
    np = _require_numpy()

    # Reversed outer axis (negative outer stride): allowed for read-only AND writable
    arr = np.arange(15.0, dtype=np.float64).reshape(3, 5)
    rev = arr[::-1, :]
    assert rev.strides[0] < 0
    assert abs(planesmod.sum3_soa(rev) - arr.sum()) < 1e-12

    out = np.zeros((3, 5), dtype=np.float64)
    out_rev = out[::-1, :]
    planesmod.transform_vec(arr, out_rev)
    assert np.allclose(out_rev[0], arr[0] + 1.0)
    assert np.allclose(out_rev[1], arr[1] * 2.0)
    assert np.allclose(out_rev[2], arr[2] + 3.0)

    # Broadcast read-only (outer stride == 0): allowed for read-only, rejected for writable
    row = np.array([1.0, 2.0, 3.0, 4.0], dtype=np.float64)
    bcast = np.broadcast_arrays(row, np.empty((3, 4)))[0]
    bcast.setflags(write=False)
    assert bcast.strides == (0, 8)
    assert abs(planesmod.sum3_soa(bcast) - 3.0 * row.sum()) < 1e-12

    # Manually construct a writable overlapping outer-strided buffer (stride == 0)
    base = np.zeros(10, dtype=np.float64)
    overlap_w = np.lib.stride_tricks.as_strided(base, shape=(3, 4), strides=(0, 8))
    assert overlap_w.flags["WRITEABLE"]
    with pytest.raises(ValueError, match="overlapping planes"):
        planesmod.transform_vec(np.ones((3, 4)), overlap_w)

    # Writable overlapping outer-strided buffer with 0 < |s| < ng * itemsize
    overlap_w2 = np.lib.stride_tricks.as_strided(base, shape=(3, 4), strides=(8, 8))
    assert overlap_w2.flags["WRITEABLE"]
    with pytest.raises(ValueError, match="overlapping planes"):
        planesmod.transform_vec(np.ones((3, 4)), overlap_w2)

    # Cross-argument aliasing: writable out overlaps one plane of input outer-strided slice
    big = np.arange(150.0, dtype=np.float64).reshape(3, 50)
    with pytest.raises(ValueError, match="aliasing"):
        planesmod.transform_vec(big[:, :5], big[:, 2:7])

    # Cross-argument non-aliasing slice in the same backing array succeeds
    big_copy = big.copy()
    planesmod.transform_vec(big_copy[:, :5], big_copy[:, 10:15])
    assert np.allclose(big_copy[0, 10:15], big[0, :5] + 1.0)
    assert np.allclose(big_copy[1, 10:15], big[1, :5] * 2.0)
    assert np.allclose(big_copy[2, 10:15], big[2, :5] + 3.0)

    # Partial-slice overlap inside a writable tuple
    buf1 = np.zeros(20, dtype=np.float64)
    buf2 = np.zeros(10, dtype=np.float64)
    with pytest.raises(ValueError, match="aliasing"):
        planesmod.transform_vec(np.ones((3, 10)), (buf1[:10], buf1[5:15], buf2))


def test_numpy_inner_strided_and_alignment_rejected():
    np = _require_numpy()

    # Inner-strided and inner-reversed 2D arrays MUST be rejected
    arr = np.zeros((3, 10), dtype=np.float64)
    with pytest.raises(ValueError, match="not contiguous"):
        planesmod.sum3_soa(arr[:, ::2])
    with pytest.raises(ValueError, match="not contiguous"):
        planesmod.sum3_soa(arr[:, ::-1])

    # Inner-strided element in tuple rejected (check index 1 diagnostic)
    x = np.arange(10.0, dtype=np.float64)
    x_ok = np.arange(5.0, dtype=np.float64)
    with pytest.raises(ValueError, match=r"arg 'gv'\[1\].*not contiguous"):
        planesmod.sum3_soa((x_ok, x[::2], x_ok))

    # Unaligned tuple element (offset=1) rejected
    raw = np.zeros(5, dtype=np.float64)
    unaligned = np.ndarray(shape=(4,), dtype=np.float64, buffer=raw, offset=1)
    aligned = np.zeros(4, dtype=np.float64)
    with pytest.raises(ValueError, match=r"arg 'gv'\[1\].*not aligned"):
        planesmod.sum3_soa((aligned, unaligned, aligned))

    # Unaligned outer-strided 2D buffer (stride not multiple of align) rejected
    raw3 = np.zeros(16, dtype=np.float64)
    unaligned_3 = np.ndarray(shape=(3, 2), dtype=np.float64, buffer=raw3, strides=(17, 8))
    with pytest.raises(ValueError, match=r"arg 'gv'\[1\].*not aligned"):
        planesmod.sum3_soa(unaligned_3)


# ---------------------------------------------------------------------------
# Parser validation tests
# ---------------------------------------------------------------------------


def _make_spec(**fn_overrides):
    fn = {
        "py_sig": "fn(gv: buffer) -> void",
        "planes": {"gv": 3},
        "c_overloads": [
            {
                "sig": "void fn_c(const double *gx, const double *gy, const double *gz, intptr_t n)",
                "map": {"gx": "gv.plane[0]", "gy": "gv.plane[1]", "gz": "gv.plane[2]", "n": "gv.plane_n"},
            }
        ],
    }
    fn.update(fn_overrides)
    return {"module": "m", "source": ["m.c"], "functions": [fn]}


def test_parser_planes_validation():
    # Unknown param in planes
    with pytest.raises(ValueError, match="Unknown or non-buffer param"):
        from_c2py_dict(_make_spec(planes={"missing": 3}), "test.c2py")

    # Scalar param in planes
    with pytest.raises(ValueError, match="Unknown or non-buffer param"):
        from_c2py_dict(_make_spec(py_sig="fn(n: int) -> void", planes={"n": 3}), "test.c2py")

    # Invalid K (bool, 0, >16)
    with pytest.raises(ValueError, match="planes"):
        from_c2py_dict(_make_spec(planes={"gv": True}), "test.c2py")
    with pytest.raises(ValueError, match="planes"):
        from_c2py_dict(_make_spec(planes={"gv": 0}), "test.c2py")
    with pytest.raises(ValueError, match="planes"):
        from_c2py_dict(_make_spec(planes={"gv": 17}), "test.c2py")

    # .plane[0] without planes:
    with pytest.raises(ValueError, match="requires 'gv' in 'planes'"):
        from_c2py_dict(_make_spec(planes={}), "test.c2py")

    # .plane[3] out of range for K=3
    with pytest.raises(ValueError, match="out of range"):
        from_c2py_dict(
            _make_spec(
                c_overloads=[
                    {
                        "sig": "void fn_c(const double *gx, intptr_t n)",
                        "map": {"gx": "gv.plane[3]", "n": "gv.plane_n"},
                    }
                ]
            ),
            "test.c2py",
        )

    # Unsubscripted .plane
    with pytest.raises(ValueError, match="must be subscripted"):
        from_c2py_dict(
            _make_spec(
                c_overloads=[
                    {
                        "sig": "void fn_c(const double *gx, intptr_t n)",
                        "map": {"gx": "gv.plane", "n": "gv.plane_n"},
                    }
                ]
            ),
            "test.c2py",
        )

    # Pointer arithmetic on .plane[0]
    with pytest.raises(ValueError, match="arithmetic on a buffer"):
        from_c2py_dict(
            _make_spec(
                c_overloads=[
                    {
                        "sig": "void fn_c(const double *gx, intptr_t n)",
                        "map": {"gx": "gv.plane[0] + 1", "n": "gv.plane_n"},
                    }
                ]
            ),
            "test.c2py",
        )

    # Array-dim C parameter mapped to .plane[0]
    with pytest.raises(ValueError, match="cannot be mapped"):
        from_c2py_dict(
            _make_spec(
                c_overloads=[
                    {
                        "sig": "void fn_c(const double gx[5], intptr_t n)",
                        "map": {"gx": "gv.plane[0]", "n": "gv.plane_n"},
                    }
                ]
            ),
            "test.c2py",
        )
