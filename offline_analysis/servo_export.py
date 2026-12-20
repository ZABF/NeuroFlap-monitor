"""Analysis export of fitted Derived servo curves."""
import json

import numpy as np


def export_servo_fit(out, result):
    """Portable numeric spline coefficients and auditable sampled/native rows."""
    import csv
    from .core import jsonable
    meta = {k: v for k, v in result.items() if k not in ('native', 'spline_arrays',
        'time_s', 'angle_deg', 'velocity_deg_s', 'acceleration_deg_s2', 'session', 'run', 'block', 'sample_kind')}
    (out / 'servo_fit.json').write_text(json.dumps(jsonable(meta), ensure_ascii=False, indent=2, allow_nan=False) + '\n', encoding='utf-8')
    arrays = dict(result['spline_arrays'])
    arrays['description_json'] = np.array(json.dumps(result['blocks']))
    np.savez_compressed(out / 'servo_splines.npz', **arrays)
    def table(name, fields, rows):
        with (out / name).open('w', newline='', encoding='utf-8-sig') as f:
            writer = csv.writer(f); writer.writerow(fields); writer.writerows(rows)
    keys = ['time_s', 'session', 'run', 'block', 'angle_deg', 'velocity_deg_s', 'acceleration_deg_s2', 'sample_kind']
    table('servo_fit.csv', keys, zip(*(result[k] for k in keys)))
    keys = ['time', 'raw', 'conflict', 'duplicate_count', 'hard_rejected', 'hampel_rejected',
            'speed_return_rejected', 'trend_rejected', 'rejected', 'fitted_angle_deg',
            'fitted_velocity_deg_s', 'fitted_acceleration_deg_s2']
    table('servo_native.csv', ['session', 'run'] + keys,
        ([n['session'], n['run']] + list(row) for n in result['native'] for row in zip(*(n[k] for k in keys))))
