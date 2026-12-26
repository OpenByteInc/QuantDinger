"""Administrator storage policy and capacity snapshots."""

from flask import jsonify, request

from app.routes.settings import settings_blp
from app.utils.auth import admin_required, login_required


@settings_blp.route('/storage', methods=['GET'])
@login_required
@admin_required
def storage_overview():
    """Show table sizes, maintenance and approximate eligible bytes."""
    from app.services.storage_maintenance import overview
    return jsonify({'code': 1, 'data': overview()})


@settings_blp.route('/storage', methods=['PUT'])
@login_required
@admin_required
def update_storage_policy():
    """Set retention for future scheduled maintenance batches."""
    from flask import g
    from app.services.storage_maintenance import save_policy

    try:
        return jsonify({'code': 1, 'data': save_policy(request.get_json(silent=True), g.user_id)})
    except ValueError:
        return jsonify({'code': 0, 'msg': 'storage.invalidPolicy'}), 400
