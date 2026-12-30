// SPDX-License-Identifier: GPL-3.0-or-later
// Standalone arithmetic for MMD Tools' Blender 3.6 BoneConverter. No Blender
// object pointers, file, window or process access. Computation follows Blender
// mathutils/Blender Foundation's single-precision axis-angle conventions.
#include <cmath>
#include <cstdint>
#include <cstring>
#include <algorithm>

namespace {
using Vec = float[3];
using Q = float[4];
struct Key { uint32_t frame; Vec translation; Q rotation; };
struct Pose { Vec translation; Q rotation; };
static_assert(sizeof(Key)==32 && sizeof(Pose)==28);

float dot(const Q& a, const Q& b) {
    return a[0]*b[0]+a[1]*b[1]+a[2]*b[2]+a[3]*b[3];
}
bool normalize(Q& q) {
    const float d=std::sqrt(dot(q,q));
    if (!(d>0) || !std::isfinite(d)) return false;
    const float k=1.f/d;
    for (float& v : q) v*=k;
    return true;
}
void transform(const float* m, const Vec& x, Vec& out) {
    for (int r=0;r<3;r++,m+=3) {
        // Matrix @ Vector: float products accumulated into a double.
        double v=0.;
        for (int i=0;i<3;i++) v+=static_cast<double>(x[i]*m[i]);
        out[r]=static_cast<float>(v);
    }
}
bool rotation(const float* m, const Q& v, const float* prev, Q& result) {
    Q input={v[3],v[0],v[1],v[2]};
    if (v[0]==0 && v[1]==0 && v[2]==0 && v[3]==0) input[0]=1.f;
    if (!normalize(input) || std::abs(input[0])>1.f) return false;
    const float half=std::acos(input[0]);
    const float s=std::sin(half);
    const float div=std::abs(s)<0.0005f?1.f:s;
    Vec axis={input[1]/div,input[2]/div,input[3]/div};
    if (axis[0]==0 && axis[1]==0 && axis[2]==0) axis[1]=1.f;
    if (std::max({std::abs(axis[0]),std::abs(axis[1]),std::abs(axis[2])})<1.e-34f) return false;
    Vec local;
    transform(m,axis,local);
    float qlen=local[0]*local[0]+local[1]*local[1]+local[2]*local[2];
    if (!std::isfinite(qlen)) return false;
    if (qlen<=1.e-35f) {
        // Same squared-length cutoff as normalize_v3_v3 in Blender 3.6:
        // near-zero axes yield the identity rotation, still sign-corrected below.
        result[0]=1.f;
        result[1]=result[2]=result[3]=0.f;
    } else {
        const float inv=1.f/std::sqrt(qlen);
        constexpr float pi=3.14159265358979323846f;
        float theta=half*2.f+pi;
        theta=(theta-(pi*2.f)*std::floor(theta/(2.f*pi))-pi)*.5f;
        result[0]=std::cos(theta);
        const float k=std::sin(theta);
        for(int i=0;i<3;++i) result[1+i]=(-local[i]*inv)*k;
        if (!normalize(result)) return false;
    }
    if (prev) {
        Q previous;
        std::memcpy(previous,prev,sizeof(previous));
        float signed_dot=dot(previous,result);
        bool flip=signed_dot<0;
        if (!(std::abs(signed_dot)>0.000004f)) {
            // Match the importer's double-precision comparison for near ties.
            double plus=0.,minus=0.;
            for (int i=0;i<4;i++) {
                double a=static_cast<double>(previous[i])+result[i];
                double b=static_cast<double>(previous[i])-result[i];
                plus+=a*a; minus+=b*b;
            }
            flip=plus<minus;
        }
        if (flip) for (float& a:result) a=-a;
    }
    return true;
}
template<int N> bool equal_values(const float (&x)[N], const float (&y)[N]) {
    for (int c=0;c<N;c++) if (x[c]!=y[c]) return false;
    return true;
}
}
extern "C" __declspec(dllexport) int __cdecl dense36_v1(
    const unsigned char* records,size_t bytes,const float* params,size_t params_count,
    float* values,size_t value_count) noexcept {
    const size_t count=bytes/sizeof(Key);
    if (!records || !params || !values || !count || count>16000000 ||
        bytes%sizeof(Key) || value_count!=count*7 || params_count!=15) return 0;
    for (int j=0;j<15;j++) if (!std::isfinite(params[j])) return 0;
    const float scale=params[9];
    const float* prev=params[10]==1.f?params+11:nullptr;
    Pose pose{};
    Key last{};
    for(size_t i=0;i<count;i++){
        Key a;
        std::memcpy(&a,records+i*sizeof(Key),sizeof(Key));
        if (!i || !equal_values(last.translation,a.translation)) {
            transform(params,a.translation,pose.translation);
            for(float& y:pose.translation){
                y*=scale;
                if(!std::isfinite(y))return 0;
            }
        }
        if (!i || !equal_values(last.rotation,a.rotation)) {
            if(!rotation(params,a.rotation,prev,pose.rotation))return 0;
        }
        std::memcpy(values+7*i,&pose,sizeof(Pose));
        prev=values+7*i+3;
        last=a;
    }
    return 1;
}
