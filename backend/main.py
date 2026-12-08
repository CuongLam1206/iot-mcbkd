from app.api.routes import api_bp
from app.services.data_service import IoTMQTTReceiver
from app.core.config import Config
from app.core.database import DatabaseManager
from app.core.logger_config import logger
from flask import Flask, send_from_directory
from flask_cors import CORS
from flask_restx import Api, Resource, fields
from datetime import datetime
from bson import ObjectId
import threading
import sys
import os

sys.path.append(os.path.join(os.path.dirname(__file__), 'app'))


sys.path.append(os.path.join(os.path.dirname(__file__), 'app'))


def create_app():
    app = Flask(__name__)
    app.config.from_object(Config)
    from app.auth import init_auth
    init_auth(app)
    from app.services.chat_service import ChatConfigurationError, ChatService
    from app.api.v1.sensors import db as sensor_db, led_service
    chat_service = ChatService(database=sensor_db, led_service=led_service)
    app.extensions['chat_service'] = chat_service

    @app.route('/api/v1/chat', methods=['POST'])
    def chat_endpoint():
        from flask import jsonify, request
        body = request.get_json(silent=True) or {}
        message = body.get('message')
        history = body.get('history', [])
        led_names = body.get('led_names', {})
        if not isinstance(led_names, dict) or len(led_names) > 4 or any(
            key not in ('LED1', 'LED2', 'LED3', 'LED4') or not isinstance(value, str)
            or not value.strip() or len(value) > 32 for key, value in led_names.items()
        ):
            return jsonify(status='error', message='led_names must map LED ids to names of at most 32 characters'), 400
        if not isinstance(message, str) or not message.strip() or len(message) > 4000:
            return jsonify(status='error', message='message is required and must be at most 4000 characters'), 400
        if not isinstance(history, list) or len(history) > 20 or any(
            not isinstance(item, dict) or item.get('role') not in ('user', 'assistant')
            or set(item) != {'role', 'content'} or not isinstance(item.get('content'), str)
            or len(item['content']) > 4000 for item in history
        ):
            return jsonify(status='error', message='history must contain up to 20 text messages'), 400
        try:
            return jsonify(status='success', **chat_service.chat(message.strip(), history=history, led_names=led_names))
        except ChatConfigurationError as exc:
            return jsonify(status='error', message=str(exc), code='chat_not_configured'), 503
        except Exception as exc:
            logger.exception('Chat request failed')
            return jsonify(status='error', message='Chat service unavailable'), 502

    @app.route('/api/v1/alerts', methods=['GET'])
    def alerts_endpoint():
        from flask import jsonify
        try:
            from app.services.status_service import StatusService
            latest = chat_service._latest()
            if not latest:
                return jsonify(status='error', message='Sensor values unavailable'), 503
            statuses = StatusService.get_sensor_statuses(latest.get('temperature'), latest.get('humidity'), latest.get('light'))
            alerts = [dict(sensor=key, **value) for key, value in statuses.items() if value.get('status') in ('cảnh báo', 'nguy hiểm', 'lỗi')]
            return jsonify(status='success', alerts=alerts, timestamp=latest.get('timestamp').isoformat() if hasattr(latest.get('timestamp'), 'isoformat') else latest.get('timestamp'))
        except Exception:
            logger.exception('Alerts request failed')
            return jsonify(status='error', message='Alerts unavailable'), 503

    from app.core.config import CONTROL_MODE
    if CONTROL_MODE not in ('mqtt', 'blynk'):
        raise ValueError('CONTROL_MODE must be mqtt or blynk')
    if CONTROL_MODE == 'blynk':
        from flask import request, jsonify
        from app.services.blynk_service import BlynkService, BlynkError
        from app.services.status_service import StatusService
        blynk = BlynkService()
        app.extensions['blynk'] = blynk

        @app.before_request
        def blynk_routes():
            path = request.path
            prefix = '/api/v1/sensors/'
            if not path.startswith(prefix):
                return None
            route = path[len(prefix):]
            if route not in ('sensor-data', 'led-control', 'led-status', 'home-data'):
                return None
            if route == 'sensor-data' and request.method != 'GET':
                return None
            try:
                if route in ('sensor-data', 'home-data') and request.method == 'GET':
                    data = blynk.get_sensor_data()
                    statuses = StatusService.get_sensor_statuses(data.get('temperature'), data.get('humidity'), data.get('light'))
                    status, color = StatusService.get_overall_status(statuses)
                    data.update(sensor_statuses=statuses, overall_status={'status': status, 'color_class': color},
                                status='partial' if any(data.get(field) is None for field in blynk.SENSOR_FIELDS) else 'success',
                                source='blynk', freshness='cloud_value_timestamp_unknown')
                    if route == 'home-data':
                        data['led_status'] = blynk.get_led_status()
                        return jsonify(status='success', data=data)
                    return jsonify(data)
                if route == 'led-status' and request.method == 'GET':
                    states = blynk.get_led_status()
                    return jsonify(status='success', data={'led_states': states,
                        'pending_commands': {}, 'source': 'blynk', 'confirmation': 'cloud_only'})
                if route == 'led-control' and request.method == 'POST':
                    body = request.get_json(silent=True) or {}
                    if body.get('led_id') not in blynk.LED_IDS or body.get('action') not in ('ON', 'OFF'):
                        return jsonify(status='error', message='Invalid LED id or action'), 400
                    result = blynk.send_led_command(body['led_id'], body['action'])
                    from app.api.v1.sensors import db as sensor_database
                    saved = sensor_database.insert_action_history({
                        'type': 'led_status', 'led': body['led_id'],
                        'action': f"{body['led_id']}_{body['action']}",
                        'state': body['action'], 'device': body['led_id'],
                        'description': 'Lệnh Blynk đã được chấp nhận, chưa xác nhận thiết bị',
                        'source': 'blynk', 'confirmation': 'cloud_only'
                    })
                    result['history_saved'] = bool(saved)
                    result['confirmation'] = 'cloud_only'
                    return jsonify(result)
            except BlynkError as exc:
                return jsonify(status='error', message=str(exc)), 502
            return None

    CORS(app, origins=[os.getenv('PUBLIC_ORIGIN', 'http://localhost:5000')],
         supports_credentials=True, methods=['GET', 'POST', 'PUT', 'DELETE', 'OPTIONS'])

    api = Api(
        app,
        version='1.0',
        title='IoT Monitoring System API',
        description='API REST cho hệ thống giám sát IoT với các chức năng quản lý dữ liệu cảm biến, điều khiển LED, phân trang, sắp xếp và tìm kiếm dữ liệu',
        doc='/docs/',
        prefix='/api/v1'
    )

    sensors_ns = api.namespace('sensors', description='API quản lý dữ liệu cảm biến và điều khiển LED')

    sensor_data_model = api.model('SensorData', {
        'temperature': fields.Float(required=False, description='Nhiệt độ (Celsius)', example=25.5),
        'humidity': fields.Float(required=False, description='Độ ẩm (%)', example=60.2),
        'light': fields.Float(required=True, description='Ánh sáng (%)', example=45.8),
        'timestamp': fields.DateTime(description='Thời gian (ISO 8601)', example='2024-01-15T10:30:00+07:00')
    })

    led_control_model = api.model('LEDControl', {
        'led_id': fields.String(required=True, description='ID của LED', enum=['LED1', 'LED2', 'LED3', 'LED4'], example='LED1'),
        'action': fields.String(required=True, description='Hành động', enum=['ON', 'OFF'], example='ON')
    })

    success_response_model = api.model('SuccessResponse', {
        'status': fields.String(description='Trạng thái', example='success'),
        'data': fields.Raw(description='Dữ liệu trả về'),
        'message': fields.String(description='Thông báo')
    })

    error_response_model = api.model('ErrorResponse', {
        'status': fields.String(description='Trạng thái', example='error'),
        'message': fields.String(description='Thông báo lỗi'),
        'error': fields.String(description='Chi tiết lỗi')
    })

    @sensors_ns.route('/sensor-data')
    class SensorDataResource(Resource):
        @sensors_ns.doc('get_latest_sensor_data',
                        description='Lấy dữ liệu cảm biến mới nhất từ ESP32',
                        responses={
                            200: 'Thành công - Trả về dữ liệu cảm biến mới nhất',
                            500: 'Lỗi server - Không thể kết nối database'
                        })
        def get(self):
            try:
                from app.core.database import DatabaseManager
                from app.services.status_service import StatusService

                db = DatabaseManager()
                data = db.get_recent_data(limit=1)

                if data:
                    doc = data[0]
                    if '_id' in doc:
                        doc['_id'] = str(doc['_id'])

                    if 'timestamp' in doc and hasattr(doc['timestamp'], 'isoformat'):
                        doc['timestamp'] = doc['timestamp'].isoformat()

                    sensor_statuses = StatusService.get_sensor_statuses(
                        doc.get('temperature'), doc.get('humidity'), doc.get('light')
                    )
                    doc['sensor_statuses'] = sensor_statuses

                    overall_status, overall_color = StatusService.get_overall_status(sensor_statuses)
                    doc['overall_status'] = {
                        'status': overall_status,
                        'color_class': overall_color
                    }

                    return doc
                else:
                    return {
                        "error": "Không có dữ liệu cảm biến",
                        "message": "Database trống hoặc chưa có dữ liệu từ ESP32"
                    }

            except Exception as e:
                return {
                    "error": f"Lỗi khi lấy dữ liệu: {str(e)}",
                    "message": "Không thể kết nối đến database"
                }, 500

    @sensors_ns.route('/sensor-data-list')
    class SensorDataListResource(Resource):
        @sensors_ns.doc('get_sensor_data_list',
                        description='Lấy danh sách dữ liệu cảm biến với phân trang, sắp xếp và tìm kiếm',
                        params={
                            'page': 'Số trang (mặc định: 1)',
                            'per_page': 'Số bản ghi mỗi trang (mặc định: 10)',
                            'limit': 'Giới hạn số bản ghi (có thể là số hoặc "all")',
                            'sample': 'Tỷ lệ lấy mẫu dữ liệu (mặc định: 1)',
                            'sort_field': 'Trường sắp xếp (timestamp, temperature, humidity, light)',
                            'sort_order': 'Thứ tự sắp xếp (asc, desc)',
                            'search': 'Từ khóa tìm kiếm',
                            'search_criteria': 'Tiêu chí tìm kiếm (all, time, temperature, humidity, light)'
                        },
                        responses={
                            200: 'Thành công - Trả về danh sách dữ liệu cảm biến',
                            500: 'Lỗi server - Không thể kết nối database'
                        })
        def get(self):
            try:
                from flask import request
                from app.core.database import DatabaseManager
                import re

                page = max(1, int(request.args.get('page', 1)))
                per_page = min(100, max(1, int(request.args.get('per_page', 10))))
                limit = request.args.get('limit', 'all')
                search_term = request.args.get('search', '')
                search_criteria = request.args.get('search_criteria', 'all')
                sort_field = request.args.get('sort_field', 'timestamp')
                sort_order = request.args.get('sort_order', 'desc')

                try:
                    sample = int(request.args.get('sample', 1))
                    if sample < 1:
                        sample = 1
                except ValueError:
                    sample = 1

                db = DatabaseManager()
                if not db.is_connected():
                    return {
                        "status": "error",
                        "data": [],
                        "message": "Không thể kết nối MongoDB; dữ liệu lịch sử chưa khả dụng"
                    }, 503

                if search_term:
                    if search_criteria == 'time':
                        data = db.search_by_time_string(search_term)
                    elif search_criteria in ['temperature', 'humidity', 'light']:
                        if search_term.replace('.', '').isdigit():
                            search_value = float(search_term)
                            criteria = {
                                f'{search_criteria}_min': search_value,
                                f'{search_criteria}_max': search_value
                            }
                            data = db.search_by_multiple_criteria(criteria)
                        else:
                            data = []
                    else:
                        criteria = {'text_search': search_term}
                        data = db.search_by_multiple_criteria(criteria)
                else:
                    data = db.get_recent_data(limit=None)

                if sort_field in ['temperature', 'humidity', 'light']:
                    reverse = sort_order == 'desc'

                    def safe_get_numeric_value(x):
                        value = x.get(sort_field)
                        if value is None:
                            return float('-inf') if reverse else float('inf')
                        try:
                            return float(value)
                        except (TypeError, ValueError):
                            return float('-inf') if reverse else float('inf')
                    data.sort(key=safe_get_numeric_value, reverse=reverse)
                elif sort_field == 'timestamp':
                    reverse = sort_order == 'desc'

                    def get_timestamp_for_sort(x):
                        ts = x.get('timestamp')
                        if isinstance(ts, str):
                            try:
                                from dateutil import parser
                                return parser.parse(ts)
                            except:
                                return datetime.min
                        elif isinstance(ts, datetime):
                            return ts
                        else:
                            return datetime.min
                    data.sort(key=get_timestamp_for_sort, reverse=reverse)

                data = data[::sample]
                if limit != 'all':
                    try:
                        data = data[:max(0, int(limit))]
                    except ValueError:
                        data = data[:10]

                def serialize_document(doc):
                    serialized = {}
                    for key, value in doc.items():
                        if isinstance(value, ObjectId):
                            serialized[key] = str(value)
                        elif isinstance(value, datetime):
                            serialized[key] = value.isoformat()
                        elif hasattr(value, 'isoformat'):
                            serialized[key] = value.isoformat()
                        else:
                            serialized[key] = value
                    return serialized

                data = [serialize_document(doc) for doc in data]

                total_count = len(data)
                start_idx = (page - 1) * per_page
                end_idx = start_idx + per_page
                paginated_data = data[start_idx:end_idx]

                return {
                    "status": "success",
                    "data": paginated_data,
                    "pagination": {
                        "page": page,
                        "per_page": per_page,
                        "total_count": total_count,
                        "total_pages": (total_count + per_page - 1) // per_page,
                        "has_prev": page > 1,
                        "has_next": end_idx < total_count
                    },
                    "sort": {
                        "field": sort_field,
                        "order": sort_order
                    },
                    "search": {
                        "term": search_term,
                        "criteria": search_criteria
                    },
                    "count": len(paginated_data),
                    "total_count": total_count
                }

            except Exception as e:
                return {
                    "error": f"Lỗi khi lấy danh sách dữ liệu: {str(e)}",
                    "message": "Không thể kết nối đến database"
                }, 500

    @sensors_ns.route('/sensor-data', methods=['POST'])
    class SensorDataAddResource(Resource):
        @sensors_ns.expect(sensor_data_model)
        @sensors_ns.doc('add_sensor_data',
                        description='Thêm dữ liệu cảm biến mới từ ESP32',
                        responses={
                            201: 'Thành công - Dữ liệu cảm biến đã được thêm',
                            400: 'Lỗi request - Thiếu trường bắt buộc',
                            500: 'Lỗi server - Không thể thêm dữ liệu vào database'
                        })
        def post(self):
            try:
                from flask import request
                from app.core.database import DatabaseManager
                from datetime import datetime

                data = request.get_json()

                required_fields = ['temperature', 'humidity', 'light']
                for field in required_fields:
                    if field not in data:
                        return {"error": f"Thiếu trường bắt buộc: {field}"}, 400

                if 'timestamp' not in data:
                    data['timestamp'] = datetime.now()

                db = DatabaseManager()
                result = db.insert_sensor_data(data)

                if result:
                    return {
                        "status": "success",
                        "message": "Dữ liệu cảm biến đã được thêm thành công",
                        "data": {
                            "id": result,
                            "temperature": data['temperature'],
                            "humidity": data['humidity'],
                            "light": data['light'],
                            "timestamp": data['timestamp']
                        }
                    }
                else:
                    return {"error": "Không thể thêm dữ liệu vào database"}, 500

            except Exception as e:
                return {
                    "error": f"Lỗi khi thêm dữ liệu: {str(e)}",
                    "message": "Không thể kết nối đến database"
                }, 500

    @sensors_ns.route('/led-control', methods=['POST'])
    class LEDControlResource(Resource):
        @sensors_ns.expect(led_control_model)
        @sensors_ns.doc('control_led',
                        description='Điều khiển LED qua MQTT',
                        responses={
                            200: 'Thành công - Lệnh điều khiển LED đã được gửi',
                            400: 'Lỗi request - Thiếu led_id hoặc action',
                            500: 'Lỗi server - Không thể gửi lệnh điều khiển'
                        })
        def post(self):
            try:
                from flask import request
                from app.services.led_control_service import LEDControlService

                data = request.get_json()
                led_id = data.get('led_id')
                action = data.get('action')

                if not led_id or not action:
                    return {"error": "led_id và action là bắt buộc"}, 400

                led_service = LEDControlService()
                result = led_service.send_led_command(led_id, action)

                if result:
                    return {
                        "status": "success",
                        "message": f"LED {led_id} đã được {action}",
                        "data": {"led_id": led_id, "action": action}
                    }
                else:
                    return {"error": "Không thể điều khiển LED"}, 500

            except Exception as e:
                return {"error": str(e)}, 500

    @sensors_ns.route('/led-status')
    class LEDStatusResource(Resource):
        @sensors_ns.doc('get_led_status',
                        description='Lấy trạng thái hiện tại của tất cả LED',
                        responses={
                            200: 'Thành công - Trả về trạng thái LED',
                            500: 'Lỗi server - Không thể lấy trạng thái LED'
                        })
        def get(self):
            try:
                from app.services.led_control_service import LEDControlService
                led_service = LEDControlService()

                led_states = led_service.get_led_status()

                pending_info = {}
                for led_id in ['LED1', 'LED2', 'LED3', 'LED4']:
                    if led_service.is_led_pending(led_id):
                        pending_info[led_id] = True
                    else:
                        pending_info[led_id] = False

                led_service.cleanup_expired_pending_commands()

                response_data = {
                    'led_states': led_states,
                    'pending_commands': pending_info
                }

                return {
                    "status": "success",
                    "data": response_data
                }

            except Exception as e:
                return {"error": str(e)}, 500

    @sensors_ns.route('/action-history')
    class ActionHistoryResource(Resource):
        @sensors_ns.doc('get_action_history',
                        description='Lấy lịch sử hành động điều khiển LED',
                        params={
                            'page': 'Số trang (mặc định: 1)',
                            'per_page': 'Số bản ghi mỗi trang (mặc định: 10)',
                            'limit': 'Giới hạn số bản ghi',
                            'sort_field': 'Trường sắp xếp (timestamp, led, state)',
                            'sort_order': 'Thứ tự sắp xếp (asc, desc)',
                            'search': 'Từ khóa tìm kiếm',
                            'device_filter': 'Lọc theo thiết bị (all, LED1, LED2, LED3, LED4)',
                            'state_filter': 'Lọc theo trạng thái (all, ON, OFF)'
                        },
                        responses={
                            200: 'Thành công - Trả về lịch sử hành động',
                            500: 'Lỗi server - Không thể lấy lịch sử hành động'
                        })
        def get(self):
            try:
                from flask import request
                from app.core.database import DatabaseManager

                page = int(request.args.get('page', 1))
                per_page = int(request.args.get('per_page', 10))
                sort_field = request.args.get('sort_field', 'timestamp')
                sort_order = request.args.get('sort_order', 'desc')
                search_term = request.args.get('search', '')
                device_filter = request.args.get('device_filter', 'all')
                state_filter = request.args.get('state_filter', 'all')
                limit = int(request.args.get('limit', 0))

                if limit > 0 and limit < per_page:
                    per_page = limit

                db = DatabaseManager()
                result = db.search_action_history(
                    search_term=search_term,
                    device_filter=device_filter,
                    state_filter=state_filter,
                    sort_field=sort_field,
                    sort_order=sort_order,
                    page=page,
                    per_page=per_page
                )

                for doc in result['data']:
                    if '_id' in doc:
                        doc['_id'] = str(doc['_id'])

                    if 'timestamp' in doc and hasattr(doc['timestamp'], 'isoformat'):
                        doc['timestamp'] = doc['timestamp'].isoformat()

                return {
                    "status": "success",
                    "data": result['data'],
                    "pagination": result['pagination'],
                    "filters": result['filters'],
                    "sort": result['sort'],
                    "count": len(result['data']),
                    "total_count": result['pagination']['total_count']
                }

            except Exception as e:
                return {"status": "error", "message": str(e), "data": []}, 500

    @sensors_ns.route('/sensor-data/chart')
    class ChartDataResource(Resource):
        @sensors_ns.doc('get_chart_data',
                        description='Lấy dữ liệu cảm biến cho biểu đồ',
                        params={
                            'limit': 'Giới hạn số bản ghi (mặc định: 50, có thể là "all")',
                            'date': 'Ngày cụ thể (YYYY-MM-DD)',
                            'timePeriod': 'Khoảng thời gian (today, 1day, 2days)'
                        },
                        responses={
                            200: 'Thành công - Trả về dữ liệu cho biểu đồ',
                            500: 'Lỗi server - Không thể lấy dữ liệu biểu đồ'
                        })
        def get(self):
            try:
                from flask import request
                from app.core.database import DatabaseManager
                from app.core.timezone_utils import get_vietnam_timezone, create_vietnam_datetime

                limit_arg = request.args.get('limit', '50')
                date_str = request.args.get('date', None)
                time_period = request.args.get('timePeriod', None)

                limit = 50
                is_all_data = False
                if limit_arg and limit_arg.lower() == 'all':
                    is_all_data = True
                    limit = None
                elif limit_arg:
                    try:
                        limit = int(limit_arg)
                        if limit <= 0:
                            limit = 50
                    except (ValueError, TypeError):
                        limit = 50

                db = DatabaseManager()
                if not db.is_connected():
                    return {"error": "Không thể kết nối MongoDB; dữ liệu biểu đồ chưa khả dụng"}, 503
                vn_tz = get_vietnam_timezone()
                end_time = datetime.now(vn_tz)

                if date_str:
                    try:
                        selected_date_local = create_vietnam_datetime(
                            *datetime.strptime(date_str, '%Y-%m-%d').timetuple()[:3],
                            hour=0, minute=0, second=0, microsecond=0
                        )
                        start_time = selected_date_local
                        end_time = selected_date_local.replace(hour=23, minute=59, second=59, microsecond=999999)
                        data = db.search_by_time_range_optimized(start_time, end_time)
                        data.sort(key=lambda x: x.get('timestamp') or datetime.min)
                        if not is_all_data and limit and len(data) > limit:
                            data = data[-limit:]
                    except ValueError:
                        data = db.get_recent_data(limit=limit)
                        data.sort(key=lambda x: x.get('timestamp') or datetime.min)
                else:
                    if is_all_data:
                        data = db.get_recent_data(limit=None)
                    else:
                        data = db.get_recent_data(limit=limit)
                    data.sort(key=lambda x: x.get('timestamp') or datetime.min)

                for doc in data:
                    if '_id' in doc:
                        doc['_id'] = str(doc['_id'])

                    if 'timestamp' in doc and hasattr(doc['timestamp'], 'isoformat'):
                        doc['timestamp'] = doc['timestamp'].isoformat()

                return data

            except Exception as e:
                return {"error": f"Lỗi khi lấy dữ liệu biểu đồ: {str(e)}"}, 500

    @sensors_ns.route('/available-dates')
    class AvailableDates(Resource):
        @sensors_ns.doc('get_available_dates',
                        description='Lấy danh sách các ngày có dữ liệu cảm biến',
                        responses={
                            200: 'Thành công',
                            500: 'Lỗi server'
                        })
        def get(self):
            try:
                db = DatabaseManager()
                collection = db.collection

                cursor = collection.find({}, {"timestamp": 1}).sort("timestamp", -1)
                data = list(cursor)

                available_dates = set()
                for item in data:
                    if 'timestamp' in item:
                        timestamp = item['timestamp']
                        if isinstance(timestamp, datetime):
                            date_str = timestamp.strftime("%Y-%m-%d")
                            available_dates.add(date_str)
                        elif isinstance(timestamp, str):
                            try:
                                dt = datetime.fromisoformat(timestamp.replace('Z', '+00:00'))
                                date_str = dt.strftime("%Y-%m-%d")
                                available_dates.add(date_str)
                            except:
                                continue

                available_dates = sorted(list(available_dates), reverse=True)

                logger.info(f"Found {len(available_dates)} dates with sensor data")

                return {
                    "status": "success",
                    "data": available_dates,
                    "count": len(available_dates)
                }

            except Exception as e:
                logger.error(f"Error getting available dates: {e}")
                return {
                    "status": "error",
                    "message": str(e),
                    "data": []
                }, 500

    @sensors_ns.route('/available-led-dates')
    class AvailableLEDDates(Resource):
        @sensors_ns.doc('get_available_led_dates',
                        description='Lấy danh sách các ngày có dữ liệu bật tắt LED',
                        responses={
                            200: 'Thành công',
                            500: 'Lỗi server'
                        })
        def get(self):
            try:
                db = DatabaseManager()
                action_collection = db.db.get_collection('action_history')

                cursor = action_collection.find({}, {"timestamp": 1}).sort("timestamp", -1)
                data = list(cursor)

                available_dates = set()
                for item in data:
                    if 'timestamp' in item:
                        timestamp = item['timestamp']
                        if isinstance(timestamp, datetime):
                            date_str = timestamp.strftime("%Y-%m-%d")
                            available_dates.add(date_str)
                        elif isinstance(timestamp, str):
                            try:
                                dt = datetime.fromisoformat(timestamp.replace('Z', '+00:00'))
                                date_str = dt.strftime("%Y-%m-%d")
                                available_dates.add(date_str)
                            except:
                                continue

                available_dates = sorted(list(available_dates), reverse=True)

                logger.info(f"Found {len(available_dates)} dates with LED action history data")

                return {
                    "status": "success",
                    "data": available_dates,
                    "count": len(available_dates)
                }

            except Exception as e:
                logger.error(f"Error getting available LED dates: {e}")
                return {
                    "status": "error",
                    "message": str(e),
                    "data": []
                }, 500

    @sensors_ns.route('/sensor-data-by-date/<string:date>')
    class SensorDataByDate(Resource):
        @sensors_ns.doc('get_sensor_data_by_date',
                        description='Lấy tất cả dữ liệu cảm biến trong một ngày cụ thể',
                        params={'date': 'Ngày cần lấy dữ liệu (format: YYYY-MM-DD)'},
                        responses={
                            200: 'Thành công',
                            400: 'Format ngày không hợp lệ',
                            500: 'Lỗi server'
                        })
        def get(self, date):
            try:
                import re
                if not re.match(r'^\d{4}-\d{2}-\d{2}$', date):
                    return {
                        "status": "error",
                        "message": "Format ngày không hợp lệ. Vui lòng dùng format: YYYY-MM-DD"
                    }, 400

                db = DatabaseManager()
                data = db.get_data_by_date(date)

                def serialize_document(doc):
                    serialized = {}
                    for key, value in doc.items():
                        if isinstance(value, ObjectId):
                            serialized[key] = str(value)
                        elif isinstance(value, datetime):
                            serialized[key] = value.isoformat()
                        elif hasattr(value, 'isoformat'):
                            serialized[key] = value.isoformat()
                        else:
                            serialized[key] = value
                    return serialized

                data = [serialize_document(doc) for doc in data]

                return {
                    "status": "success",
                    "data": data,
                    "count": len(data),
                    "date": date
                }

            except Exception as e:
                logger.error(f"Error getting sensor data by date: {e}")
                return {
                    "status": "error",
                    "message": str(e)
                }, 500

    @sensors_ns.route('/thresholds')
    class ThresholdResource(Resource):
        @sensors_ns.doc('get_thresholds',
                        description='Lấy cấu hình ngưỡng cảm biến hiện tại',
                        responses={
                            200: 'Thành công',
                            500: 'Lỗi server'
                        })
        def get(self):
            try:
                from app.services.threshold_service import ThresholdService
                thresholds = ThresholdService.get_thresholds()
                return {
                    "status": "success",
                    "data": thresholds
                }
            except Exception as e:
                logger.error(f"Error getting thresholds: {e}")
                return {
                    "status": "error",
                    "message": str(e)
                }, 500

        @sensors_ns.doc('update_thresholds',
                        description='Cập nhật cấu hình ngưỡng cảm biến',
                        responses={
                            200: 'Thành công',
                            400: 'Dữ liệu không hợp lệ',
                            500: 'Lỗi server'
                        })
        @sensors_ns.expect(api.model('ThresholdUpdate', {
            'temperature': fields.Raw(description='Ngưỡng nhiệt độ'),
            'humidity': fields.Raw(description='Ngưỡng độ ẩm'),
            'light': fields.Raw(description='Ngưỡng ánh sáng')
        }))
        def post(self):
            try:
                from app.services.threshold_service import ThresholdService
                from flask import request

                data = request.get_json()

                is_valid, message = ThresholdService.validate_thresholds(data)
                if not is_valid:
                    return {
                        "status": "error",
                        "message": message
                    }, 400

                result = ThresholdService.update_thresholds(data)

                if result.get("status") == "success":
                    return result, 200
                else:
                    return result, 500

            except Exception as e:
                logger.error(f"Error updating thresholds: {e}")
                return {
                    "status": "error",
                    "message": str(e)
                }, 500

    api.add_namespace(sensors_ns)

    app.register_blueprint(api_bp)

    @app.route('/login')
    def serve_login():
        return send_from_directory('../frontend/public', 'login.html')

    @app.route('/')
    def serve_frontend():
        return send_from_directory('../frontend/public', 'home-page.html')

    @app.route('/<path:filename>')
    def serve_static(filename):
        return send_from_directory('../frontend/public', filename)

    @app.route('/src/<path:filename>')
    def serve_src(filename):
        return send_from_directory('../frontend/src', filename)

    return app


def start_mqtt_receiver():
    mqtt_receiver = IoTMQTTReceiver()
    mqtt_receiver.start_receiving()


def main():
    app = create_app()

    use_reloader = True
    debug_mode = True

    try:
        debug_mode = app.config.get('DEBUG', True)
    except Exception:
        pass

    is_main_process = True
    if debug_mode:
        is_main_process = (os.environ.get('WERKZEUG_RUN_MAIN') == 'true')

    if is_main_process:
        from app.core.config import CONTROL_MODE, BLYNK_SENSOR_POLL_SECONDS
        if CONTROL_MODE == 'blynk':
            from app.services.blynk_service import BlynkSensorPoller
            from app.api.v1.sensors import db as sensor_database
            poller = BlynkSensorPoller(app.extensions['blynk'], BLYNK_SENSOR_POLL_SECONDS, lambda: sensor_database)
            poller.start()
        else:
            mqtt_thread = threading.Thread(target=start_mqtt_receiver, daemon=True)
            mqtt_thread.start()

    app.run(host="0.0.0.0", port=5000, debug=debug_mode)


if __name__ == "__main__":
    main()
