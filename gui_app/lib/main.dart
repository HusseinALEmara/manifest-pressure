import 'dart:async';
import 'dart:convert';
import 'dart:html' as html;

import 'package:flutter/material.dart';

void main() => runApp(const ManifestPressureApp());

// --- colours: one dark, modern palette ---
const Color kBg = Color(0xFF0A0F1A);
const Color kPanel = Color(0xFF111827);
const Color kPanelLight = Color(0xFF172033);
const Color kAccent = Color(0xFF2DD4BF);
const Color kText = Color(0xFFE5E7EB);
const Color kMuted = Color(0xFF94A3B8);
const Color kWarn = Color(0xFFF59E0B);
const Color kError = Color(0xFFF87171);

class ManifestPressureApp extends StatelessWidget {
  const ManifestPressureApp({super.key});

  @override
  Widget build(BuildContext context) {
    return MaterialApp(
      title: 'Manifest Pressure',
      debugShowCheckedModeBanner: false,
      theme: ThemeData(
        useMaterial3: true,
        brightness: Brightness.dark,
        colorScheme: ColorScheme.fromSeed(seedColor: kAccent, brightness: Brightness.dark),
        scaffoldBackgroundColor: kBg,
        fontFamily: 'Segoe UI',
      ),
      home: const HomePage(),
    );
  }
}

class HomePage extends StatefulWidget {
  const HomePage({super.key});

  @override
  State<HomePage> createState() => _HomePageState();
}

class _HomePageState extends State<HomePage> {
  Map<String, dynamic> state = <String, dynamic>{};
  String? error;
  Timer? timer;
  bool pollInFlight = false;
  final ScrollController logScroll = ScrollController();

  @override
  void initState() {
    super.initState();
    poll();
    timer = Timer.periodic(const Duration(milliseconds: 600), (_) => poll());
  }

  @override
  void dispose() {
    timer?.cancel();
    logScroll.dispose();
    super.dispose();
  }

  Future<void> poll() async {
    if (pollInFlight) return;
    pollInFlight = true;
    try {
      final request = await html.HttpRequest.request('/api/state', method: 'GET');
      final data = jsonDecode(request.responseText ?? '{}') as Map<String, dynamic>;
      if (!mounted) return;
      setState(() {
        state = data;
        error = null;
      });
      if (logScroll.hasClients) {
        logScroll.jumpTo(logScroll.position.maxScrollExtent);
      }
    } catch (exc) {
      if (mounted) setState(() => error = 'The tool is not answering. Is it still running?');
    } finally {
      pollInFlight = false;
    }
  }

  Future<Map<String, dynamic>> post(String path, [Object? body]) async {
    final request = await html.HttpRequest.request(
      path,
      method: 'POST',
      requestHeaders: {'Content-Type': 'application/json'},
      sendData: body == null ? null : jsonEncode(body),
    );
    return jsonDecode(request.responseText ?? '{}') as Map<String, dynamic>;
  }

  void toast(String text, {bool bad = false}) {
    if (!mounted) return;
    ScaffoldMessenger.of(context).showSnackBar(SnackBar(
      content: Text(text),
      backgroundColor: bad ? const Color(0xFF7F1D1D) : const Color(0xFF134E4A),
      behavior: SnackBarBehavior.floating,
      width: 420,
    ));
  }

  Future<void> act(Future<void> Function() work) async {
    try {
      await work();
    } catch (exc) {
      toast('$exc', bad: true);
    }
  }

  // --- the actions ---

  Future<void> scanNow() async {
    final answer = await post('/api/scan');
    toast(answer['ok'] == true ? 'Scan started.' : '${answer['error'] ?? 'Could not start.'}', bad: answer['ok'] != true);
  }

  Future<void> pasteLinks() async {
    final controller = TextEditingController();
    final urls = await showDialog<List<String>>(
      context: context,
      builder: (context) => AlertDialog(
        backgroundColor: kPanel,
        title: const Text('Paste links'),
        content: SizedBox(
          width: 560,
          child: TextField(
            controller: controller,
            maxLines: 10,
            style: const TextStyle(fontFamily: 'Consolas', fontSize: 13),
            decoration: const InputDecoration(
              hintText: 'One link per line (https://...)',
              border: OutlineInputBorder(),
            ),
          ),
        ),
        actions: [
          TextButton(onPressed: () => Navigator.pop(context), child: const Text('Cancel')),
          FilledButton(
            onPressed: () {
              final found = controller.text
                  .split('\n')
                  .map((line) => line.trim())
                  .where((line) => line.startsWith('http://') || line.startsWith('https://'))
                  .toList();
              Navigator.pop(context, found);
            },
            child: const Text('Compress'),
          ),
        ],
      ),
    );
    if (urls == null || urls.isEmpty) return;
    await act(() async {
      final answer = await post('/api/links', {'urls': urls});
      toast(answer['ok'] == true ? '${urls.length} link(s) added to the work.' : '${answer['error']}', bad: answer['ok'] != true);
    });
  }

  Future<void> chooseFile() async {
    final input = html.FileUploadInputElement()
      ..accept = 'video/*,audio/*,image/*'
      ..click();
    final file = await input.onChange.first.then((_) => input.files?.isNotEmpty == true ? input.files!.first : null);
    if (file == null) return;
    final reader = html.FileReader();
    reader.readAsArrayBuffer(file);
    await reader.onLoad.first;
    final bytes = (reader.result as List<int>);
    toast('Uploading ${file.name} (${(file.size / 1e6).toStringAsFixed(1)} MB)...');
    final request = await html.HttpRequest.request(
      '/api/upload?name=${Uri.encodeComponent(file.name)}',
      method: 'POST',
      requestHeaders: {'Content-Type': 'application/octet-stream'},
      sendData: bytes,
    );
    final answer = jsonDecode(request.responseText ?? '{}') as Map<String, dynamic>;
    toast(answer['ok'] == true ? 'Started on ${file.name}.' : '${answer['error']}', bad: answer['ok'] != true);
  }

  Future<void> openFolder(String key) async {
    await post('/api/open', {'folder': key});
  }

  Future<void> openSettings() async {
    final answer = await post('/api/settings');
    toast(answer['ok'] == true ? 'The settings opened in a terminal.' : '${answer['error']}', bad: answer['ok'] != true);
  }

  // --- the widgets ---

  @override
  Widget build(BuildContext context) {
    final busy = state['busy'] == true;
    final title = (state['title'] ?? '').toString();
    final step = (state['step'] ?? '').toString();
    final pct = (state['pct'] as num?)?.toDouble() ?? 0.0;
    final log = (state['log'] as List?)?.map((e) => e.toString()).toList() ?? <String>[];
    final total = state['compressed_total'] ?? 0;
    final inRun = state['compressed_now'] ?? 0;
    final skipped = state['compressed_skipped'] ?? 0;
    final version = (state['version'] ?? '').toString();

    return Scaffold(
      body: SafeArea(
        child: Padding(
          padding: const EdgeInsets.all(22),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              _header(busy, version),
              const SizedBox(height: 18),
              Expanded(
                child: Row(
                  crossAxisAlignment: CrossAxisAlignment.stretch,
                  children: [
                    Expanded(flex: 3, child: _workPanel(title, step, pct, busy, log)),
                    const SizedBox(width: 18),
                    SizedBox(width: 340, child: _sidePanel(total, inRun, skipped, busy)),
                  ],
                ),
              ),
            ],
          ),
        ),
      ),
    );
  }

  Widget _header(bool busy, String version) {
    return Row(
      children: [
        Container(
          width: 46,
          height: 46,
          decoration: BoxDecoration(
            gradient: const LinearGradient(colors: [kAccent, Color(0xFF3B82F6)]),
            borderRadius: BorderRadius.circular(14),
          ),
          child: const Center(
            child: Text('MP', style: TextStyle(color: Colors.black, fontWeight: FontWeight.w900, fontSize: 17)),
          ),
        ),
        const SizedBox(width: 14),
        Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            const Text('Manifest Pressure', style: TextStyle(fontSize: 22, fontWeight: FontWeight.w800, color: kText, letterSpacing: 0.2)),
            Text(version.isEmpty ? 'small films that play everywhere' : 'version $version - small films that play everywhere',
                style: const TextStyle(color: kMuted, fontSize: 13)),
          ],
        ),
        const Spacer(),
        if (error != null)
          _pill('The tool is not answering', kError)
        else
          _pill(busy ? 'Working' : 'Ready', busy ? kWarn : kAccent, pulse: busy),
      ],
    );
  }

  Widget _pill(String text, Color color, {bool pulse = false}) {
    return Container(
      padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 8),
      decoration: BoxDecoration(
        color: kPanel,
        borderRadius: BorderRadius.circular(30),
        border: Border.all(color: color.withAlpha(120)),
      ),
      child: Row(
        mainAxisSize: MainAxisSize.min,
        children: [
          Container(
            width: 9,
            height: 9,
            decoration: BoxDecoration(color: color, shape: BoxShape.circle),
          ),
          const SizedBox(width: 8),
          Text(text, style: TextStyle(color: color, fontWeight: FontWeight.w600, fontSize: 13)),
        ],
      ),
    );
  }

  Widget _workPanel(String title, String step, double pct, bool busy, List<String> log) {
    return _Panel(
      child: Padding(
        padding: const EdgeInsets.all(20),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Row(
              children: [
                const Text('NOW WORKING', style: TextStyle(color: kMuted, fontSize: 12, fontWeight: FontWeight.w700, letterSpacing: 1.2)),
                const Spacer(),
                if (busy) const SizedBox(width: 16, height: 16, child: CircularProgressIndicator(strokeWidth: 2, color: kAccent)),
              ],
            ),
            const SizedBox(height: 10),
            Text(
              title.isEmpty ? (busy ? 'Preparing...' : 'Nothing is running') : title,
              maxLines: 2,
              overflow: TextOverflow.ellipsis,
              style: const TextStyle(fontSize: 24, fontWeight: FontWeight.w700, color: kText),
            ),
            const SizedBox(height: 6),
            Text(step.isEmpty ? 'Choose a file, paste links, or scan the folder of originals.' : step,
                style: const TextStyle(color: kMuted, fontSize: 14)),
            const SizedBox(height: 16),
            ClipRRect(
              borderRadius: BorderRadius.circular(8),
              child: LinearProgressIndicator(
                value: (pct / 100).clamp(0.0, 1.0),
                minHeight: 12,
                backgroundColor: kPanelLight,
                valueColor: const AlwaysStoppedAnimation<Color>(kAccent),
              ),
            ),
            const SizedBox(height: 8),
            Align(
              alignment: Alignment.centerRight,
              child: Text('${pct.toStringAsFixed(0)}%', style: const TextStyle(color: kAccent, fontWeight: FontWeight.w700)),
            ),
            const SizedBox(height: 10),
            const Text('ACTIVITY', style: TextStyle(color: kMuted, fontSize: 12, fontWeight: FontWeight.w700, letterSpacing: 1.2)),
            const SizedBox(height: 8),
            Expanded(
              child: Container(
                decoration: BoxDecoration(color: kBg, borderRadius: BorderRadius.circular(12), border: Border.all(color: kPanelLight)),
                child: ListView.builder(
                  controller: logScroll,
                  padding: const EdgeInsets.all(10),
                  itemCount: log.length,
                  itemBuilder: (context, index) => Padding(
                    padding: const EdgeInsets.symmetric(vertical: 2),
                    child: Text(
                      log[index],
                      style: TextStyle(
                        fontFamily: 'Consolas',
                        fontSize: 12,
                        color: log[index].startsWith('[ERROR]') || log[index].toLowerCase().contains('failed') ? kError : kMuted,
                      ),
                    ),
                  ),
                ),
              ),
            ),
          ],
        ),
      ),
    );
  }

  Widget _sidePanel(int total, int inRun, int skipped, bool busy) {
    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        _Panel(
          child: Padding(
            padding: const EdgeInsets.all(18),
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                const Text('COMPRESSED FILES', style: TextStyle(color: kMuted, fontSize: 12, fontWeight: FontWeight.w700, letterSpacing: 1.2)),
                const SizedBox(height: 12),
                Row(
                  children: [
                    _number('$total', 'on this computer'),
                    const SizedBox(width: 24),
                    _number('$inRun', 'in this run'),
                  ],
                ),
                const SizedBox(height: 10),
                Text('$skipped skipped  -  the number falls when a result is deleted', style: const TextStyle(color: kMuted, fontSize: 11)),
              ],
            ),
          ),
        ),
        const SizedBox(height: 14),
        _Panel(
          child: Padding(
            padding: const EdgeInsets.all(18),
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.stretch,
              children: [
                const Text('DO SOMETHING', style: TextStyle(color: kMuted, fontSize: 12, fontWeight: FontWeight.w700, letterSpacing: 1.2)),
                const SizedBox(height: 12),
                FilledButton.icon(
                  onPressed: busy ? null : () => act(scanNow),
                  icon: const Icon(Icons.radar),
                  label: const Text('Scan now'),
                  style: FilledButton.styleFrom(backgroundColor: kAccent, foregroundColor: Colors.black, padding: const EdgeInsets.symmetric(vertical: 14)),
                ),
                const SizedBox(height: 8),
                OutlinedButton.icon(onPressed: busy ? null : () => act(chooseFile), icon: const Icon(Icons.upload_file), label: const Text('Compress a file')),
                const SizedBox(height: 8),
                OutlinedButton.icon(onPressed: busy ? null : () => act(pasteLinks), icon: const Icon(Icons.link), label: const Text('Paste links')),
                const SizedBox(height: 18),
                const Divider(color: kPanelLight),
                const SizedBox(height: 6),
                _linkTile(Icons.folder_open, 'Originals folder', () => openFolder('inputs_folder')),
                _linkTile(Icons.folder_special, 'Results folder', () => openFolder('results_folder')),
                _linkTile(Icons.settings, 'Settings (terminal)', () => act(openSettings)),
              ],
            ),
          ),
        ),
        const Spacer(),
        const Text('The terminal command `mfpc` stays available beside this window.',
            style: TextStyle(color: kMuted, fontSize: 11), textAlign: TextAlign.center),
      ],
    );
  }

  Widget _number(String value, String label) {
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Text(value, style: const TextStyle(fontSize: 34, fontWeight: FontWeight.w800, color: kText, height: 1.0)),
        Text(label, style: const TextStyle(color: kMuted, fontSize: 12)),
      ],
    );
  }

  Widget _linkTile(IconData icon, String text, VoidCallback onTap) {
    return InkWell(
      onTap: onTap,
      borderRadius: BorderRadius.circular(10),
      child: Padding(
        padding: const EdgeInsets.symmetric(vertical: 9, horizontal: 4),
        child: Row(
          children: [
            Icon(icon, size: 18, color: kMuted),
            const SizedBox(width: 10),
            Text(text, style: const TextStyle(color: kText, fontSize: 13)),
          ],
        ),
      ),
    );
  }
}

class _Panel extends StatelessWidget {
  const _Panel({required this.child});
  final Widget child;

  @override
  Widget build(BuildContext context) {
    return Container(
      decoration: BoxDecoration(
        color: kPanel,
        borderRadius: BorderRadius.circular(18),
        border: Border.all(color: kPanelLight),
      ),
      clipBehavior: Clip.antiAlias,
      child: child,
    );
  }
}
