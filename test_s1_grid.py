import sys
sys.path.insert(0, 'src')

from hlsgrits.s1_grid_builder import build_s1_aligned_grid

print('Testing build_s1_aligned_grid() for tile 46SEG...')
transform, width, height, xs, ys, crs = build_s1_aligned_grid('46SEG')

print(f'CRS: {crs}')
print(f'Dimensions: {width} × {height} pixels')
print(f'Origin (UL): ({transform.c:.1f}, {transform.f:.1f})')
print(f'X range: [{xs[0]:.1f}, {xs[-1]:.1f}]')
print(f'Y range: [{ys[0]:.1f}, {ys[-1]:.1f}]')
print(f'Resolution: {transform.a:.1f}m × {abs(transform.e):.1f}m')
print('')
print('✓ S1 grid builder test PASSED!')
