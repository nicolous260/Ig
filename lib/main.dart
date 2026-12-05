import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:url_launcher/url_launcher.dart';
import 'package:webview_flutter/webview_flutter.dart';

const kBg = Color(0xFF141415);
const kPanel = Color(0xFF19191B);
const kPanel2 = Color(0xFF232325);
const kLine = Color(0x14EDEDED);
const kAccent = Color(0xFFFF4F93);
const kOnAccent = Color(0xFF1A0A12);
const kDim = Color(0xFFA1A1A6);
const kErr = Color(0xFFE5484D);

void main() {
  WidgetsFlutterBinding.ensureInitialized();
  SystemChrome.setSystemUIOverlayStyle(const SystemUiOverlayStyle(
    statusBarColor: Colors.transparent,
    statusBarIconBrightness: Brightness.light,
    systemNavigationBarColor: kBg,
    systemNavigationBarIconBrightness: Brightness.light,
  ));
  runApp(const IgServeApp());
}

class IgServeApp extends StatelessWidget {
  const IgServeApp({super.key});

  @override
  Widget build(BuildContext context) {
    return MaterialApp(
      title: 'IGSERVE',
      debugShowCheckedModeBanner: false,
      theme: ThemeData(
        brightness: Brightness.dark,
        scaffoldBackgroundColor: kBg,
        colorScheme: const ColorScheme.dark(primary: kAccent, surface: kPanel),
        inputDecorationTheme: InputDecorationTheme(
          filled: true,
          fillColor: kPanel,
          border: OutlineInputBorder(
            borderRadius: BorderRadius.circular(8),
            borderSide: const BorderSide(color: kLine),
          ),
          enabledBorder: OutlineInputBorder(
            borderRadius: BorderRadius.circular(8),
            borderSide: const BorderSide(color: kLine),
          ),
        ),
      ),
      home: const Home(),
    );
  }
}

String normalizeUrl(String s) {
  s = s.trim();
  if (s.isEmpty) return s;
  if (!s.startsWith('http://') && !s.startsWith('https://')) s = 'http://$s';
  while (s.endsWith('/')) {
    s = s.substring(0, s.length - 1);
  }
  return s;
}

String? basicAuth(String password) => password.isEmpty
    ? null
    : 'Basic ${base64Encode(utf8.encode('igserve:$password'))}';

/// Returns null when the server answers like IGSERVE, otherwise a short reason.
Future<String?> testServer(String server, String password) async {
  final client = HttpClient()..connectionTimeout = const Duration(seconds: 6);
  try {
    final req = await client.getUrl(Uri.parse('$server/api/health'));
    final auth = basicAuth(password);
    if (auth != null) req.headers.set('Authorization', auth);
    final res = await req.close().timeout(const Duration(seconds: 8));
    if (res.statusCode == 401) return 'Wrong password';
    if (res.statusCode != 200) return 'Server answered ${res.statusCode}';
    final body = await res.transform(utf8.decoder).join();
    final j = jsonDecode(body);
    if (j is Map && j['app'] == 'igserve') return null;
    return 'That address is not an IGSERVE server';
  } on TimeoutException {
    return 'No answer, is the server running?';
  } catch (e) {
    return "Can't connect, check the address and that the server is running";
  } finally {
    client.close(force: true);
  }
}

class Home extends StatefulWidget {
  const Home({super.key});

  @override
  State<Home> createState() => _HomeState();
}

class _HomeState extends State<Home> with WidgetsBindingObserver {
  static const _chan = MethodChannel('igserve/share');
  static final _igRe = RegExp(r'https?://(?:www\.|m\.)?instagram\.com/[^\s]+',
      caseSensitive: false);

  bool _ready = false;
  bool _setup = false;
  bool _loading = true;
  String? _server;
  String _password = '';
  String? _error;
  String? _pendingUrl;
  String? _lastClip;
  WebViewController? _ctl;

  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addObserver(this);
    _chan.setMethodCallHandler((call) async {
      if (call.method == 'share') _onShare(call.arguments as String?);
    });
    _boot();
  }

  @override
  void dispose() {
    WidgetsBinding.instance.removeObserver(this);
    super.dispose();
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    if (state == AppLifecycleState.resumed) {
      Future.delayed(const Duration(milliseconds: 400), _checkClipboard);
    }
  }

  String? _extract(String? text) {
    if (text == null) return null;
    final m = _igRe.firstMatch(text);
    if (m == null) return null;
    return m.group(0)!.replaceAll(RegExp(r'[).,;!]+$'), '');
  }

  // Share > IGSERVE
  void _onShare(String? text) {
    final url = _extract(text);
    if (url == null) return;
    _lastClip = url;
    if (_server == null || _server!.isEmpty) {
      _pendingUrl = url;
    } else {
      setState(() => _setup = false);
      _load(url);
    }
  }

  Future<void> _boot() async {
    final p = await SharedPreferences.getInstance();
    _server = p.getString('server');
    _password = p.getString('pw') ?? '';
    try {
      _pendingUrl = _extract(await _chan.invokeMethod<String>('initial'));
    } catch (_) {}
    _ready = true;
    if (_server != null && _server!.isNotEmpty) {
      final u = _pendingUrl;
      _pendingUrl = null;
      if (u != null) _lastClip = u;
      _load(u);
      if (u == null) {
        Future.delayed(const Duration(milliseconds: 1200), _checkClipboard);
      }
    } else if (mounted) {
      setState(() {});
    }
  }

  // Offer to save an Instagram link that was just copied.
  Future<void> _checkClipboard() async {
    if (!mounted || _server == null || _server!.isEmpty || _setup) return;
    try {
      final d = await Clipboard.getData(Clipboard.kTextPlain);
      final url = _extract(d?.text);
      if (url == null || url == _lastClip) return;
      _lastClip = url;
      final p = await SharedPreferences.getInstance();
      if (p.getString('lastClip') == url) return;
      await p.setString('lastClip', url);
      if (!mounted) return;
      final m = ScaffoldMessenger.of(context);
      m.hideCurrentSnackBar();
      m.showSnackBar(SnackBar(
        content: const Text('Instagram link copied'),
        duration: const Duration(seconds: 8),
        behavior: SnackBarBehavior.floating,
        backgroundColor: kPanel2,
        action: SnackBarAction(
          label: 'Save',
          textColor: kAccent,
          onPressed: () => _load(url),
        ),
      ));
    } catch (_) {}
  }

  WebViewController _makeController() {
    final host = Uri.parse(_server!).host;
    return WebViewController()
      ..setJavaScriptMode(JavaScriptMode.unrestricted)
      ..setBackgroundColor(kBg)
      ..addJavaScriptChannel('Native', onMessageReceived: (m) => _onJs(m.message))
      ..setNavigationDelegate(NavigationDelegate(
        onPageStarted: (_) {
          if (mounted) setState(() => _loading = true);
        },
        onPageFinished: (_) {
          if (mounted) setState(() => _loading = false);
        },
        onWebResourceError: (e) {
          if (e.isForMainFrame ?? true) {
            if (mounted) {
              setState(() {
                _loading = false;
                _error = e.description;
              });
            }
          }
        },
        onHttpAuthRequest: (req) {
          if (_password.isNotEmpty) {
            req.onProceed(
                WebViewCredential(user: 'igserve', password: _password));
          } else {
            req.onCancel();
          }
        },
        onNavigationRequest: (r) {
          final u = Uri.tryParse(r.url);
          if (u == null) return NavigationDecision.prevent;
          if (u.queryParameters['dl'] == '1') {
            final seg = u.pathSegments;
            final name = seg.length >= 2
                ? 'igserve_${seg[seg.length - 2]}_${seg.last}'
                : 'igserve_${seg.isEmpty ? 'media' : seg.last}';
            _saveFiles([
              {'url': u.toString(), 'name': name}
            ]);
            return NavigationDecision.prevent;
          }
          if (r.isMainFrame && u.host != host) {
            launchUrl(u, mode: LaunchMode.externalApplication);
            return NavigationDecision.prevent;
          }
          return NavigationDecision.navigate;
        },
      ));
  }

  void _load([String? saveUrl]) {
    if (_server == null || _server!.isEmpty) return;
    final start = saveUrl == null
        ? _server!
        : '${_server!}/?url=${Uri.encodeComponent(saveUrl)}';
    setState(() {
      _error = null;
      _loading = true;
      _ctl ??= _makeController();
    });
    _ctl!.loadRequest(Uri.parse(start));
  }

  // Messages from the web UI.
  Future<void> _onJs(String raw) async {
    Map<String, dynamic> m;
    try {
      m = jsonDecode(raw) as Map<String, dynamic>;
    } catch (_) {
      return;
    }
    switch (m['t']) {
      case 'save':
        final files = (m['files'] as List)
            .map((e) => Map<String, dynamic>.from(e as Map))
            .toList();
        await _saveFiles(files);
        break;
      case 'settings':
        setState(() => _setup = true);
        break;
      case 'paste':
        final d = await Clipboard.getData(Clipboard.kTextPlain);
        _ctl?.runJavaScript(
            'window.onClip&&onClip(${jsonEncode(d?.text ?? '')})');
        break;
      case 'copy':
        await Clipboard.setData(
            ClipboardData(text: (m['text'] ?? '').toString()));
        break;
      case 'open':
        final u = Uri.tryParse((m['url'] ?? '').toString());
        if (u != null) launchUrl(u, mode: LaunchMode.externalApplication);
        break;
    }
  }

  Future<void> _saveFiles(List<Map<String, dynamic>> files) async {
    var ok = 0;
    var fail = 0;
    for (final f in files) {
      try {
        final r = await _chan.invokeMethod<bool>('download', {
          'url': f['url'],
          'name': f['name'],
          'auth': basicAuth(_password),
        });
        if (r == true) {
          ok++;
        } else {
          fail++;
        }
      } catch (_) {
        fail++;
      }
    }
    _ctl?.runJavaScript('window.onSaved&&onSaved($ok,$fail)');
  }

  Future<void> _saveSettings(String server, String pw) async {
    final p = await SharedPreferences.getInstance();
    await p.setString('server', server);
    await p.setString('pw', pw);
    final changed = server != _server || pw != _password;
    _server = server;
    _password = pw;
    if (changed) _ctl = null;
    final u = _pendingUrl;
    _pendingUrl = null;
    if (!mounted) return;
    setState(() => _setup = false);
    _load(u);
  }

  Future<void> _onBack() async {
    final hasServer = _server != null && _server!.isNotEmpty;
    if (_setup && hasServer) {
      setState(() => _setup = false);
      return;
    }
    final c = _ctl;
    if (!_setup && c != null && await c.canGoBack()) {
      await c.goBack();
    } else {
      SystemNavigator.pop();
    }
  }

  @override
  Widget build(BuildContext context) {
    final hasServer = _server != null && _server!.isNotEmpty;
    Widget body;
    if (!_ready) {
      body = const Center(child: CircularProgressIndicator(color: kAccent));
    } else if (_setup || !hasServer) {
      body = SetupView(
        server: _server ?? '',
        password: _password,
        onSave: _saveSettings,
        onCancel: hasServer ? () => setState(() => _setup = false) : null,
      );
    } else {
      body = Stack(children: [
        if (_ctl != null && _error == null) WebViewWidget(controller: _ctl!),
        if (_error != null) _errorView(),
        if (_loading && _error == null)
          const Positioned(
            top: 0,
            left: 0,
            right: 0,
            child: LinearProgressIndicator(
                minHeight: 2, color: kAccent, backgroundColor: kBg),
          ),
      ]);
    }
    return PopScope(
      canPop: false,
      onPopInvokedWithResult: (didPop, _) {
        if (!didPop) _onBack();
      },
      child: Scaffold(body: SafeArea(child: body)),
    );
  }

  Widget _errorView() {
    return Center(
      child: Padding(
        padding: const EdgeInsets.all(28),
        child: Column(mainAxisSize: MainAxisSize.min, children: [
          const Icon(Icons.cloud_off, size: 44, color: kDim),
          const SizedBox(height: 14),
          const Text("Can't reach your server",
              style: TextStyle(fontSize: 18, fontWeight: FontWeight.w500)),
          const SizedBox(height: 6),
          Text(_server ?? '',
              textAlign: TextAlign.center,
              style: const TextStyle(color: kDim, fontSize: 13)),
          const SizedBox(height: 4),
          Text(_error ?? '',
              textAlign: TextAlign.center,
              style: const TextStyle(color: kDim, fontSize: 12)),
          const SizedBox(height: 22),
          FilledButton(
            style: FilledButton.styleFrom(
                backgroundColor: kAccent,
                foregroundColor: kOnAccent,
                minimumSize: const Size(160, 48),
                shape: RoundedRectangleBorder(
                    borderRadius: BorderRadius.circular(8))),
            onPressed: () => _load(),
            child: const Text('Try again'),
          ),
          TextButton(
            onPressed: () => setState(() => _setup = true),
            child: const Text('Change server'),
          ),
        ]),
      ),
    );
  }
}

class SetupView extends StatefulWidget {
  const SetupView({
    super.key,
    required this.server,
    required this.password,
    required this.onSave,
    this.onCancel,
  });

  final String server;
  final String password;
  final Future<void> Function(String server, String password) onSave;
  final VoidCallback? onCancel;

  @override
  State<SetupView> createState() => _SetupViewState();
}

class _SetupViewState extends State<SetupView> {
  late final TextEditingController _s =
      TextEditingController(text: widget.server);
  late final TextEditingController _p =
      TextEditingController(text: widget.password);
  bool _busy = false;
  String? _msg;

  @override
  void dispose() {
    _s.dispose();
    _p.dispose();
    super.dispose();
  }

  Future<void> _connect({bool force = false}) async {
    final server = normalizeUrl(_s.text);
    if (server.isEmpty) {
      setState(() => _msg = 'Enter your server address');
      return;
    }
    setState(() {
      _busy = true;
      _msg = null;
    });
    final err = force ? null : await testServer(server, _p.text);
    if (!mounted) return;
    if (err == null) {
      await widget.onSave(server, _p.text);
    } else {
      setState(() {
        _busy = false;
        _msg = err;
      });
    }
  }

  @override
  Widget build(BuildContext context) {
    return Center(
      child: SingleChildScrollView(
        padding: const EdgeInsets.all(24),
        child: ConstrainedBox(
          constraints: const BoxConstraints(maxWidth: 420),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              const Text('igserve',
                  style: TextStyle(
                      fontSize: 32,
                      height: 1.15,
                      fontWeight: FontWeight.w500)),
              const SizedBox(height: 6),
              const Text('Connect to the server that saves your Instagram posts',
                  style: TextStyle(color: kDim, fontSize: 15)),
              const SizedBox(height: 26),
              TextField(
                controller: _s,
                keyboardType: TextInputType.url,
                autocorrect: false,
                enableSuggestions: false,
                decoration: const InputDecoration(
                    labelText: 'Server address',
                    hintText: 'http://127.0.0.1:8090'),
              ),
              const SizedBox(height: 12),
              TextField(
                controller: _p,
                obscureText: true,
                decoration: const InputDecoration(
                    labelText: 'Password (only if you set one)'),
              ),
              if (_msg != null) ...[
                const SizedBox(height: 12),
                Text(_msg!,
                    style: const TextStyle(
                        color: kErr, fontSize: 14)),
              ],
              const SizedBox(height: 18),
              FilledButton(
                style: FilledButton.styleFrom(
                    backgroundColor: kAccent,
                    foregroundColor: kOnAccent,
                    minimumSize: const Size.fromHeight(48),
                    shape: RoundedRectangleBorder(
                        borderRadius: BorderRadius.circular(8))),
                onPressed: _busy ? null : () => _connect(),
                child: _busy
                    ? const SizedBox(
                        width: 22,
                        height: 22,
                        child: CircularProgressIndicator(
                            strokeWidth: 2.5, color: kOnAccent))
                    : const Text('Connect',
                        style: TextStyle(
                            fontSize: 16, fontWeight: FontWeight.w600)),
              ),
              if (_msg != null && !_busy)
                TextButton(
                  onPressed: () => _connect(force: true),
                  child: const Text('Save anyway'),
                ),
              if (widget.onCancel != null)
                TextButton(
                    onPressed: widget.onCancel, child: const Text('Cancel')),
              const SizedBox(height: 22),
              Container(
                padding: const EdgeInsets.all(14),
                decoration: BoxDecoration(
                  color: kPanel,
                  borderRadius: BorderRadius.circular(12),
                  border: Border.all(color: kLine),
                ),
                child: const Text(
                  'Server running in Termux on this phone? Use http://127.0.0.1:8090 '
                  '(or whichever port you started it on).\n\n'
                  'On a VPS: http://your-server-ip:8080',
                  style: TextStyle(color: kDim, fontSize: 13.5, height: 1.45),
                ),
              ),
            ],
          ),
        ),
      ),
    );
  }
}
