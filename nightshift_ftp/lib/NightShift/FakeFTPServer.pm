package NightShift::FakeFTPServer;

# 本地 FTP 替身（无端口版）：控制连接与每条数据连接均由调用方
# 预建的 AF_UNIX socketpair 承载。行为由 JSON 配置驱动，可在运行间切换。
# 两家供方使用完全相同的欢迎提示与 FEAT，目录行为各自独立。
# 仅依赖 Perl 核心模块。

use strict;
use warnings;
use JSON::PP ();
use File::Basename ();
use File::Spec ();
use File::stat ();

sub new {
    my ($class, %args) = @_;
    my $config_path = $args{config_path};
    open my $fh, '<', $config_path or die "open config $config_path: $!";
    local $/;
    my $config = JSON::PP->new->utf8->decode(<$fh>);
    close $fh;

    return bless {
        config       => $config,
        control      => $args{control_socket},
        server_ends  => $args{server_ends},
        server_log   => $args{server_log},
    }, $class;
}

sub log_line {
    my ($self, $conn_id, $direction, $line) = @_;
    return unless defined $self->{server_log};
    my $fh = $self->{server_log};
    $line =~ s/\r\n$//;
    print $fh sprintf("[conn %d] %s %s\n", $conn_id, $direction, $line);
}

sub run {
    my $self = shift;
    $self->handle_connection($self->{control}, 1);
    close $self->{control};
}

sub handle_connection {
    my ($self, $ctrl, $conn_id) = @_;
    my $cfg = $self->{config};
    $ctrl->autoflush(1);

    if (ref $cfg->{banner} eq 'ARRAY') {
        $self->send_lines($ctrl, $conn_id, @{ $cfg->{banner} });
    } else {
        $self->send_line($ctrl, $conn_id, $cfg->{banner});
    }

    my $cwd = '/';
    my $data_socket;
    my $authed = 0;

    while (defined(my $raw = <$ctrl>)) {
        $raw =~ s/\r\n\z//;
        $self->log_line($conn_id, '>>>', $raw);
        my ($cmd, $arg) = $raw =~ /\A(\S+)(?:\s+(.*))?\z/;
        $cmd = defined $cmd ? uc($cmd) : '';
        $arg = defined $arg ? $arg : '';

        if ($cmd eq 'QUIT') {
            $self->send_line($ctrl, $conn_id, '221 bye, session closed');
            last;
        }
        elsif ($cmd eq 'USER') {
            $self->send_line($ctrl, $conn_id, "331 user $arg accepted, password required");
        }
        elsif ($cmd eq 'PASS') {
            $authed = 1;
            $self->send_line($ctrl, $conn_id, '230 logged in, proceed');
        }
        elsif ($cmd eq 'SYST') {
            $self->send_line($ctrl, $conn_id, '215 UNIX Type: L8 (common build)');
        }
        elsif ($cmd eq 'FEAT') {
            my @out = ('211-Features:');
            push @out, map { " $_" } @{ $cfg->{feat} };
            push @out, '211 End';
            $self->send_lines($ctrl, $conn_id, @out);
        }
        elsif ($cmd eq 'PWD') {
            $self->send_line($ctrl, $conn_id, qq{257 "$cwd" is current directory});
        }
        elsif ($cmd eq 'TYPE') {
            $self->send_line($ctrl, $conn_id, "200 Type set to $arg");
        }
        elsif ($cmd eq 'NOOP') {
            $self->send_line($ctrl, $conn_id, '200 NOOP ok');
        }
        elsif ($cmd eq 'CWD') {
            my $next = $self->resolve_path($cwd, $arg);
            $cwd = $next;
            $self->send_line($ctrl, $conn_id, qq{250 CWD successful, "$cwd" is current directory});
        }
        elsif ($cmd eq 'PASV' || $cmd eq 'EPSV') {
            # 与客户端一一对应的预建数据连接；回复中的端口仅作记录。
            $data_socket = shift @{ $self->{server_ends} };
            die "server data socket pool exhausted" unless defined $data_socket;
            $data_socket->autoflush(1);
            if ($cmd eq 'EPSV') {
                $self->send_line($ctrl, $conn_id, '229 Entering Extended Passive Mode (|||9000|)');
            } else {
                $self->send_line($ctrl, $conn_id,
                    '227 Entering Passive Mode (127,0,0,1,35,40)');
            }
        }
        elsif ($cmd eq 'MLSD') {
            my $dir = $self->resolve_path($cwd, $arg);
            my $behavior = ($cfg->{mlsd} || {})->{$dir} || 'ok';
            $self->handle_mlsd($ctrl, $conn_id, $data_socket, $dir, $behavior);
            $data_socket = undef;
        }
        elsif ($cmd eq 'NLST') {
            my $dir = $self->resolve_path($cwd, $arg);
            my $behavior = ($cfg->{nlst} || {})->{$dir} || 'ok';
            $self->handle_nlst($ctrl, $conn_id, $data_socket, $dir, $behavior);
            $data_socket = undef;
        }
        elsif ($cmd eq 'RETR') {
            $self->handle_retr($ctrl, $conn_id, $data_socket, $cwd, $arg);
            $data_socket = undef;
        }
        else {
            $self->send_line($ctrl, $conn_id, "502 command $cmd not implemented by this double");
        }
    }
}

sub send_line {
    my ($self, $ctrl, $conn_id, $line) = @_;
    $line .= "\r\n" unless $line =~ /\r\n\z/;
    print $ctrl $line;
    $self->log_line($conn_id, '<<<', $line);
}

sub send_lines {
    my ($self, $ctrl, $conn_id, @lines) = @_;
    $self->send_line($ctrl, $conn_id, $_) for @lines;
}

sub disk_path {
    my ($self, $virt) = @_;
    my $root = $self->{config}{root};
    my @parts = grep { length $_ } split m{/}, $virt;
    return File::Spec->catdir($root, @parts);
}

sub handle_mlsd {
    my ($self, $ctrl, $conn_id, $data, $dir, $behavior) = @_;

    if ($behavior eq '502') {
        close $data if defined $data;
        $self->send_line($ctrl, $conn_id, '502 MLSD not allowed on this directory');
        return;
    }

    $self->send_line($ctrl, $conn_id, '150 Opening ASCII mode data connection for MLSD');

    if ($behavior eq '426') {
        close $data if defined $data;
        $self->send_line($ctrl, $conn_id,
            '426 Connection closed; transfer aborted, no machine listing delivered');
        return;
    }

    my $abs = $self->disk_path($dir);
    my @lines = $self->build_mlsd($abs, $dir);
    for my $line (@lines) {
        print $data $line, "\r\n";
        $self->log_line($conn_id, 'DATA', $line);
    }
    close $data;
    $self->send_line($ctrl, $conn_id,
        sprintf('226 MLSD transfer complete, %d machine fact line(s)', scalar @lines));
}

sub handle_nlst {
    my ($self, $ctrl, $conn_id, $data, $dir, $behavior) = @_;

    if ($behavior eq '502') {
        close $data if defined $data;
        $self->send_line($ctrl, $conn_id, '502 NLST not allowed on this directory');
        return;
    }

    $self->send_line($ctrl, $conn_id, '150 Opening ASCII mode data connection for NLST');

    if ($behavior eq '426') {
        close $data if defined $data;
        $self->send_line($ctrl, $conn_id,
            '426 Connection closed; transfer aborted, no name list delivered');
        return;
    }

    my $abs = $self->disk_path($dir);
    my @names = $self->list_names($abs);
    for my $name (@names) {
        print $data $name, "\r\n";
        $self->log_line($conn_id, 'DATA', $name);
    }
    close $data;
    $self->send_line($ctrl, $conn_id,
        sprintf('226 NLST transfer complete, %d name line(s)', scalar @names));
}

sub handle_retr {
    my ($self, $ctrl, $conn_id, $data, $cwd, $arg) = @_;
    my $virt = $self->resolve_path($cwd, $arg);
    my $abs = $self->disk_path($virt);
    unless (-f $abs) {
        $self->send_line($ctrl, $conn_id, "550 $arg: no such file");
        return;
    }
    $self->send_line($ctrl, $conn_id, "150 Opening BINARY mode data connection for $arg");
    open my $in, '<:raw', $abs or do {
        close $data if defined $data;
        $self->send_line($ctrl, $conn_id, "550 $arg: cannot open");
        return;
    };
    my $bytes = 0;
    while (my $n = read($in, my $buf, 4096)) {
        print $data $buf;
        $bytes += $n;
    }
    close $in;
    close $data;
    $self->send_line($ctrl, $conn_id,
        sprintf('226 RETR transfer complete, %d byte(s)', $bytes));
}

sub build_mlsd {
    my ($self, $abs, $virt) = @_;
    opendir my $dh, $abs or return ();
    my @entries = sort grep { $_ ne '.' && $_ ne '..' } readdir $dh;
    closedir $dh;

    my @lines;
    for my $name (@entries) {
        my $path = File::Spec->catfile($abs, $name);
        my $st = File::stat::stat($path);
        my $is_dir = -d $path;
        my $size = $is_dir ? 0 : $st->size;
        my @t = localtime($st->mtime);
        my $modify = sprintf('%04d%02d%02d%02d%02d%02d',
            $t[5] + 1900, $t[4] + 1, $t[3], $t[2], $t[1], $t[0]);
        my $type = $is_dir ? 'dir' : 'file';
        push @lines, "type=$type;size=$size;modify=$modify; $name";
    }
    return @lines;
}

sub list_names {
    my ($self, $abs) = @_;
    opendir my $dh, $abs or return ();
    my @names = sort grep { $_ ne '.' && $_ ne '..' } readdir $dh;
    closedir $dh;
    return @names;
}

sub resolve_path {
    my ($self, $cwd, $arg) = @_;
    $arg = '' unless defined $arg;
    my $base = $arg =~ m{\A/} ? '' : $cwd;
    my @parts = grep { length $_ && $_ ne '.' } split m{/}, "$base/$arg";
    my @clean;
    for my $p (@parts) {
        if ($p eq '..') { pop @clean }
        else { push @clean, $p }
    }
    return '/' . join('/', @clean);
}

1;
