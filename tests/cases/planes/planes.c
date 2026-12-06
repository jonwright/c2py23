#include <stdint.h>

static double _nearest_int(double x) {
    long long n = (long long)(x >= 0.0 ? (x + 0.5) : (x - 0.5));
    return (double)n;
}

int score_aos_f64(const double *ubi, const double *gv, intptr_t ng, double tol) {
    intptr_t i;
    int count = 0;
    for (i = 0; i < ng; i++) {
        double x = gv[i * 3 + 0];
        double y = gv[i * 3 + 1];
        double z = gv[i * 3 + 2];
        double h = ubi[0] * x + ubi[1] * y + ubi[2] * z;
        double dh = h - _nearest_int(h);
        if (dh < 0.0) dh = -dh;
        if (dh <= tol) count++;
    }
    return count;
}

int score_soa_f64(const double *ubi, const double *gx, const double *gy,
                  const double *gz, intptr_t ng, double tol) {
    intptr_t i;
    int count = 0;
    for (i = 0; i < ng; i++) {
        double h = ubi[0] * gx[i] + ubi[1] * gy[i] + ubi[2] * gz[i];
        double dh = h - _nearest_int(h);
        if (dh < 0.0) dh = -dh;
        if (dh <= tol) count++;
    }
    return count;
}

int score_aos_f32(const double *ubi, const float *gv, intptr_t ng, double tol) {
    intptr_t i;
    int count = 0;
    for (i = 0; i < ng; i++) {
        double x = (double)gv[i * 3 + 0];
        double y = (double)gv[i * 3 + 1];
        double z = (double)gv[i * 3 + 2];
        double h = ubi[0] * x + ubi[1] * y + ubi[2] * z;
        double dh = h - _nearest_int(h);
        if (dh < 0.0) dh = -dh;
        if (dh <= tol) count++;
    }
    return count;
}

int score_soa_f32(const double *ubi, const float *gx, const float *gy,
                  const float *gz, intptr_t ng, double tol) {
    intptr_t i;
    int count = 0;
    for (i = 0; i < ng; i++) {
        double h = ubi[0] * (double)gx[i] + ubi[1] * (double)gy[i] + ubi[2] * (double)gz[i];
        double dh = h - _nearest_int(h);
        if (dh < 0.0) dh = -dh;
        if (dh <= tol) count++;
    }
    return count;
}

void xfrm_aos_aos(const double *xyz, double *out, intptr_t n) {
    intptr_t i;
    for (i = 0; i < n; i++) {
        out[i * 3 + 0] = xyz[i * 3 + 0] + 1.0;
        out[i * 3 + 1] = xyz[i * 3 + 1] * 2.0;
        out[i * 3 + 2] = xyz[i * 3 + 2] + 3.0;
    }
}

void xfrm_aos_soa(const double *xyz, double *ox, double *oy, double *oz, intptr_t n) {
    intptr_t i;
    for (i = 0; i < n; i++) {
        ox[i] = xyz[i * 3 + 0] + 1.0;
        oy[i] = xyz[i * 3 + 1] * 2.0;
        oz[i] = xyz[i * 3 + 2] + 3.0;
    }
}

void xfrm_soa_aos(const double *x, const double *y, const double *z, double *out, intptr_t n) {
    intptr_t i;
    for (i = 0; i < n; i++) {
        out[i * 3 + 0] = x[i] + 1.0;
        out[i * 3 + 1] = y[i] * 2.0;
        out[i * 3 + 2] = z[i] + 3.0;
    }
}

void xfrm_soa_soa(const double *x, const double *y, const double *z,
                  double *ox, double *oy, double *oz, intptr_t n) {
    intptr_t i;
    for (i = 0; i < n; i++) {
        ox[i] = x[i] + 1.0;
        oy[i] = y[i] * 2.0;
        oz[i] = z[i] + 3.0;
    }
}

void geom6_soa(const double *x, const double *y, const double *z,
               double *o0, double *o1, double *o2,
               double *o3, double *o4, double *o5, intptr_t n) {
    intptr_t i;
    for (i = 0; i < n; i++) {
        double xi = x[i];
        double yi = y[i];
        double zi = z[i];
        o0[i] = xi + yi;
        o1[i] = yi + zi;
        o2[i] = zi + xi;
        o3[i] = xi - yi;
        o4[i] = yi - zi;
        o5[i] = zi - xi;
    }
}

double sum3_soa_scalar(const double *gx, const double *gy, const double *gz, intptr_t n) {
    intptr_t i;
    double acc = 0.0;
    for (i = 0; i < n; i++) {
        acc += gx[i] + gy[i] + gz[i];
    }
    return acc;
}

double sum3_soa_unroll(const double *gx, const double *gy, const double *gz, intptr_t n) {
    intptr_t i;
    double acc0 = 0.0;
    double acc1 = 0.0;
    for (i = 0; i + 1 < n; i += 2) {
        acc0 += gx[i] + gy[i] + gz[i];
        acc1 += gx[i + 1] + gy[i + 1] + gz[i + 1];
    }
    for (; i < n; i++) {
        acc0 += gx[i] + gy[i] + gz[i];
    }
    return acc0 + acc1;
}

int which_aos(const double *gv, intptr_t ng) {
    (void)gv;
    (void)ng;
    return 1;
}

int which_soa(const double *gx, const double *gy, const double *gz, intptr_t ng) {
    (void)gx;
    (void)gy;
    (void)gz;
    (void)ng;
    return 2;
}
