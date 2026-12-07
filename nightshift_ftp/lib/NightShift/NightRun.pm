package NightShift::NightRun;

# 夜班取数客户端：所有能力判断都基于本会话的实际回复码，
# 结构化事件写入回单 JSON，原始 FTP 对话写入转录文件。
# 历史成功只决定"先尝试什么"，不代替本会话证据。

use strict;
use warnings;
use Net::FTP ();
use JSON::PP ();
use Digest::SHA ();
use File::Basename ();
use File::Path ();
use Time::Piece;

sub new {
    my ($class, %args) = @_;
    my $self = bless {
        vendor        => $args{vendor},
        host          => $args{host},
        port          => $args{port},
        account       => $args{account},
        password      => $args{password},
        download_dir  => $args{download_dir},
        store_path    => $args{store_path},
        transcript    => $args{transcript},
        timeout       => $args{timeout} || 15,
        steps         => [],
        transfers     => [],
        seq           => 0,
        ftp           => undef,
    }, $class;
    return $self;
}

sub now_stamp {
    my $t = localtime;
    return $t->strftime('%Y-%m-%dT%H:%M:%S');
}

sub load_store {
    my ($self) = @_;
    return {} unless -f $self->{store_path};
    open my $fh, '<', $self->{store_path} or die "open store: $!";
    local $/;
    my $data = eval { JSON::PP->new->utf8->decode(<$fh>) };
    close $fh;
    return $data || {};
}

sub save_store {
    my ($self, $store) = @_;
    File::Path::make_path(File::Basename::dirname($self->{store_path}));
    open my $fh, '>:utf8', $self->{store_path} or die "write store: $!";
    print $fh JSON::PP->new->utf8->pretty->canonical(1)->encode($store);
    close $fh;
}

sub store_key {
    my ($self, $dir) = @_;
    return join('|', $self->{vendor}, $dir);
}

sub attach_ftp {
    my ($self, $ftp, $session_no) = @_;

    my $banner = $ftp->message;
    $ftp->login($self->{account}, $self->{password});
    my $login_code = $ftp->code;
    my $login_message = $ftp->message;
    $ftp->binary;

    $self->{ftp} = $ftp;
    $self->{banner} = $banner;

    $self->record({
        session => $session_no, command => 'USER/PASS',
        phase => 'login', code => $login_code,
        message => $login_message,
        account => $self->{account},
        verdict => $login_code == 230 ? 'ok' : 'error',
    });

    return $ftp;
}

sub tie_stderr {
    my ($self) = @_;
    return undef unless defined $self->{transcript};
    File::Path::make_path(File::Basename::dirname($self->{transcript}));
    open(my $saved, '>&', \*STDERR) or die "dup stderr: $!";
    open(my $log, '>>:utf8', $self->{transcript}) or die "open transcript: $!";
    $log->autoflush(1);
    open(STDERR, '>&', $log) or die "redirect stderr: $!";
    return $saved;
}

sub release_stderr {
    my ($self, $saved) = @_;
    return unless defined $saved;
    open(STDERR, '>&', $saved);
}

sub collect_feat {
    my ($self, $session_no) = @_;
    my $ftp = $self->{ftp};

    my $ok = $ftp->feature('MLSD');
    my $raw = [$ftp->message];
    my @declared;
    for my $line (@$raw) {
        if ($line =~ /^\s+(\S+)/) { push @declared, $1 }
    }

    $self->record({
        session => $session_no, command => 'FEAT',
        phase => 'capability-negotiation',
        code => $ftp->code,
        message => join('', @$raw),
        declared_features => \@declared,
        mlsd_declared => scalar(grep { /^MLSD\b/i } @declared) ? 1 : 0,
        verdict => $ftp->code == 211 ? 'ok' : 'error',
    });

    return {
        raw             => $raw,
        declared        => \@declared,
        mlsd_declared   => scalar(grep { /^MLSD\b/i } @declared) ? 1 : 0,
    };
}

sub record {
    my ($self, $event) = @_;
    $self->{seq}++;
    $event->{seq} = $self->{seq};
    $event->{at} = now_stamp();
    push @{ $self->{steps} }, $event;
    return $event;
}

# 单次 MLSD 尝试。返回 (状态, 行数组)
# 状态：
#   complete  -> 终态 226，行数组可信（可能为空表）
#   rejected  -> 控制通道 5xx（如 502），命令未被接受
#   aborted   -> 150 之后终态 4xx/5xx（如 426），行数组不可信
#   error     -> 其他失败
sub try_mlsd {
    my ($self, $session_no, $dir) = @_;
    my $ftp = $self->{ftp};

    # 5xx 时 _list_cmd 返回 undef；列表上下文里强制归一为空列表，
    # 避免把 undef 误计成一行数据。
    my @rows = grep { defined } $ftp->_list_cmd('MLSD', $dir);
    my $code = $ftp->code;
    my $msg  = $ftp->message;

    $self->record({
        session => $session_no, command => 'MLSD', arg => $dir,
        phase => 'directory-listing',
        code => $code, message => $msg,
        data_lines => scalar(@rows),
        data => \@rows,
        verdict => $self->classify($code, 'MLSD'),
    });

    return ('complete', \@rows) if $code == 226;
    return ('rejected', [])     if $code >= 500 && $code < 600;
    return ('aborted', [])      if $code >= 400 && $code < 500;
    return ('error', []);
}

sub try_nlst {
    my ($self, $session_no, $dir) = @_;
    my $ftp = $self->{ftp};

    # 被动模式下 nlst() 返回数据连接对象；ls() 同样发送 NLST，
    # 但经 _list_cmd 读完全部数据并关闭数据连接，返回名字数组，
    # 关闭时取回的终态回复可经 $ftp->code 读取。
    my @names = grep { defined } $ftp->ls($dir);
    my $code = $ftp->code;
    my $msg  = $ftp->message;

    $self->record({
        session => $session_no, command => 'NLST', arg => $dir,
        phase => 'directory-listing-fallback',
        code => $code, message => $msg,
        data_lines => scalar(@names),
        data => \@names,
        verdict => $self->classify($code, 'NLST'),
    });

    return ('complete', \@names) if $code == 226;
    return ('rejected', [])      if $code >= 500 && $code < 600;
    return ('aborted', [])       if $code >= 400 && $code < 500;
    return ('error', []);
}

sub classify {
    my ($self, $code, $cmd) = @_;
    return 'ok'             if $code == 226;
    return 'command-denied' if $code >= 500 && $code < 600;
    return 'transfer-aborted' if $code >= 400 && $code < 500;
    return 'unexpected';
}

# 按允许的尝试序列列举目录，并给出覆盖结论。
# $hint：历史成功方法（MLSD/NLST），undef 时按 FEAT 决定。
sub list_directory {
    my ($self, %args) = @_;
    my $session_no = $args{session};
    my $dir        = $args{dir};
    my $hint       = $args{hint};          # 历史成功方法
    my $mlsd_declared = $args{mlsd_declared};
    my $forced_order  = $args{probe_order}; # 验证性复跑：显式指定尝试序列

    my @order;
    if (defined $forced_order && @$forced_order) {
        @order = @$forced_order;
    }
    elsif (defined $hint && $hint =~ /^(MLSD|NLST)$/) {
        @order = $hint eq 'MLSD' ? qw(MLSD NLST) : qw(NLST);
    } else {
        @order = $mlsd_declared ? qw(MLSD NLST) : qw(NLST);
    }

    my $coverage = {
        dir => $dir,
        attempt_order => \@order,
        hint_source => defined $forced_order ? 'forced-probe-order'
                      : defined $hint ? 'prior-success-receipt'
                      : 'feat-declaration',
        covered => 0,
        method => undef,
        names => [],
        empty => undef,
        reason => undef,
    };

    for my $method (@order) {
        my ($status, $rows);
        if ($method eq 'MLSD') {
            ($status, $rows) = $self->try_mlsd($session_no, $dir);
        } else {
            ($status, $rows) = $self->try_nlst($session_no, $dir);
        }

        if ($status eq 'complete') {
            my @names;
            if ($method eq 'MLSD') {
                for my $line (@$rows) {
                    if ($line =~ /type=(?:file|cdir|pdir);.*?\s+(\S+)\s*$/) {
                        push @names, $1;
                    }
                }
            } else {
                @names = @$rows;
            }
            $coverage->{covered} = 1;
            $coverage->{method}  = $method;
            $coverage->{names}   = \@names;
            $coverage->{empty}   = scalar(@$rows) == 0 ? 1 : 0;
            $coverage->{reason}  = 'terminal-226';
            return ($coverage, $method);
        }

        if ($status eq 'rejected') {
            $coverage->{reason} = "$method-5xx-command-denied";
            next;
        }
        if ($status eq 'aborted') {
            $coverage->{reason} = "$method-4xx-transfer-aborted";
            next;
        }
        $coverage->{reason} = "$method-error";
        next;
    }

    $coverage->{reason} ||= 'all-methods-failed';
    return ($coverage, undef);
}

sub fetch_file {
    my ($self, %args) = @_;
    my $session_no = $args{session};
    my $remote      = $args{remote};
    my $ftp = $self->{ftp};

    File::Path::make_path($self->{download_dir});
    my $local = File::Spec->catfile($self->{download_dir}, File::Basename::basename($remote));

    my $ok = $ftp->get($remote, $local);
    my $code = $ftp->code;
    my $msg  = $ftp->message;

    my $record = {
        session => $session_no, command => 'RETR', arg => $remote,
        phase => 'file-transfer',
        code => $code, message => $msg,
        local_path => $local,
        verdict => ($code == 226 ? 'ok' : 'failed'),
    };

    if ($ok && -f $local) {
        open my $fh, '<:raw', $local or die "read $local: $!";
        my $sha = Digest::SHA->new('SHA-256');
        $sha->addfile($fh);
        close $fh;
        $record->{bytes} = -s $local;
        $record->{sha256} = $sha->hexdigest;
    }
    push @{ $self->{transfers} }, $record;
    $self->record($record);
    return $record;
}

sub quit {
    my ($self, $session_no) = @_;
    my $ftp = $self->{ftp};
    return unless $ftp;
    $ftp->quit;
    $self->record({
        session => $session_no, command => 'QUIT',
        phase => 'teardown', code => $ftp->code,
        message => $ftp->message,
        verdict => $ftp->code == 221 ? 'ok' : 'unexpected',
    });
    $self->{ftp} = undef;
}

sub write_receipt {
    my ($self, $path, $extra) = @_;
    my $receipt = {
        run_id      => $extra->{run_id},
        started_at  => $extra->{started_at},
        finished_at => now_stamp(),
        vendor      => $self->{vendor},
        account     => $self->{account},
        banner      => $self->{banner},
        feat        => $extra->{feat},
        coverage    => $extra->{coverage},
        steps       => $self->{steps},
        transfers   => $self->{transfers},
        verdict     => $extra->{verdict},
    };
    File::Path::make_path(File::Basename::dirname($path));
    open my $fh, '>:utf8', $path or die "write receipt: $!";
    print $fh JSON::PP->new->utf8->pretty->canonical(1)->encode($receipt);
    close $fh;
    return $path;
}

1;
