# Run remotely with Puppet's bundled Ruby. Only identity fields leave the host.
require 'json'
require 'yaml'
require 'shellwords'
require 'open3'

module FleetrollWorkerIdentity
  KEYS = %w[provisionerId workerType workerGroup workerId].freeze
  LINUX_DIRECT_CONFIG = '/home/cltbld/generic-worker.config'.freeze
  LINUX_DIRECT_COMMAND = "/usr/local/bin/generic-worker run --config '#{LINUX_DIRECT_CONFIG}' 2>&1 | logger -t generic-worker".freeze

  def self.worker_index(args)
    # Match the executable (or a shell's script), never arbitrary arguments:
    # `logger -t generic-worker` is not a worker process.
    index = %w[sh bash dash].include?(File.basename(args.first || '')) ? 1 : 0
    return nil unless args[index]

    name = File.basename(args[index])
    return nil if name == 'generic-worker-session-test' && args[index + 1] != 'run'

    index if name.match?(/\A(?:generic-worker(?:-simple|-multiuser|-session-test)?|start-worker|run-generic-worker\.sh|run-start-worker\.sh|worker-runner\.sh)\z/)
  end

  def self.config_from_args(args)
    # Wrappers pass their arguments directly to start-worker/generic-worker.
    index = worker_index(args)
    return nil unless index

    tail = args[(index + 1)..]
    flag = tail.index { |arg| %w[--config -config].include?(arg) }
    path = flag ? tail[flag + 1] : tail.find { |arg| arg.start_with?('--config=', '-config=') }&.split('=', 2)&.last
    if !path && File.basename(args[index]).match?(/start-worker|worker-runner/)
      path = tail.find { |arg| arg.start_with?('/') }
    end
    # Relative config paths need a working directory; do not guess.
    path if path&.start_with?('/')
  end

  def self.extract(config)
    return nil unless config.is_a?(Hash)

    provider = config['provider']
    if provider.is_a?(Hash) && provider['workerPoolID'].is_a?(String)
      provisioner, type = provider['workerPoolID'].split('/', 2)
      identity = {
        'provisionerId' => provisioner, 'workerType' => type,
        'workerGroup' => provider['workerGroup'], 'workerId' => provider['workerID']
      }
    else
      identity = config.select { |key, _| KEYS.include?(key) }
    end
    return nil unless KEYS.all? { |key| identity[key].is_a?(String) && identity[key].match?(/\A[a-zA-Z0-9_-]+\z/) }

    identity
  end

  def self.collect(os:, commands:, plist_paths: nil, linux_root: '/')
    unsupported = false
    active_paths = []
    wrapper_paths = []
    commands.each do |command|
      begin
        args = Shellwords.split(command)
        index = worker_index(args)
        next unless index

        path = config_from_args(args)
        active = File.basename(args[index]).match?(/\A(?:generic-worker(?:-simple|-multiuser|-session-test)?|start-worker)\z/)
        # A running worker with an unresolvable config must not fall back to
        # a possibly stale wrapper or conventional path.
        unsupported = true if active && !path
        (active ? active_paths : wrapper_paths) << path if path
      rescue ArgumentError
        nil
      end
    end
    return { 'status' => 'unsupported_launch_config' } if unsupported

    # A shell wrapper can still reference a retired runner config while its
    # child generic-worker runs directly. Only use wrapper hints when no actual
    # worker executable supplies a configuration; active runners still agree.
    paths = (active_paths.empty? ? wrapper_paths : active_paths).uniq

    if paths.empty? && os == 'Darwin'
      plists = plist_paths || ([
        '/Library/LaunchAgents/net.generic.worker.plist',
        '/Library/LaunchDaemons/com.mozilla.genericworker.plist',
        '/Library/LaunchDaemons/org.mozilla.worker-runner.plist'
      ] + Dir.glob('/Users/*/Library/LaunchAgents/org.mozilla.worker-runner.plist'))
      paths = plists.filter_map do |plist|
        next unless File.file?(plist)

        output, _, status = Open3.capture3('/usr/bin/plutil', '-extract', 'ProgramArguments', 'json', '-o', '-', plist)
        return { 'status' => 'invalid_launch_config' } unless status.success?

        config_from_args(JSON.parse(output))
      end.uniq
    elsif paths.empty?
      launcher = File.join(linux_root, '/usr/local/bin/run-start-worker.sh')
      if os == 'Linux' && File.file?(launcher) &&
         File.foreach(launcher).any? { |line| line.strip == LINUX_DIRECT_COMMAND }
        # v115 uses the direct config even when the worker is stopped.
        paths = [File.join(linux_root, LINUX_DIRECT_CONFIG)]
      else
        # Older managed launchers use start-worker with this runner config.
        legacy_path = File.join(linux_root, '/etc/start-worker.yml')
        paths = [legacy_path] if File.file?(legacy_path)
      end
    end

    return { 'status' => 'missing' } if paths.empty?

    # Running runner and generic-worker may refer to two files. Verify they
    # agree instead of arbitrarily picking one (or a stale leftover config).
    identities = paths.map do |path|
      text = File.read(path)
      config = begin
        JSON.parse(text)
      rescue JSON::ParserError
        YAML.safe_load(text)
      end
      extract(config)
    end
    return { 'status' => 'invalid' } if identities.any?(&:nil?)
    return { 'status' => 'ambiguous' } unless identities.uniq.length == 1

    { 'status' => 'ok', 'identity' => identities.first }
  rescue Errno::ENOENT
    { 'status' => 'missing' }
  rescue Errno::EACCES
    { 'status' => 'unreadable' }
  rescue StandardError
    # Parser exceptions can contain config content, including credentials.
    { 'status' => 'invalid' }
  end
end

if $PROGRAM_NAME == __FILE__
  commands, _, status = Open3.capture3('/bin/ps', '-axo', 'command=')
  result = if status.success?
    FleetrollWorkerIdentity.collect(os: ARGV.fetch(0), commands: commands.lines)
  else
    { 'status' => 'process_lookup_failed' }
  end
  puts JSON.generate(result)
end
