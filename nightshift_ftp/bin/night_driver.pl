#!/usr/bin/perl
use strict;
use warnings;
use FindBin qw($Bin);
use lib "$Bin/../lib";
use Getopt::Long qw(GetOptions);
use IO::Socket::UNIX ();
use Socket qw(AF_UNIX SOCK_STREAM PF_UNSPEC);
use NightShift::FakeFTPServer ();
use NightShift::FTP::Pair ();
use NightShift::NightRun ();
use File::Path ();
use File::Basename ();

my %opt = (fetch => 0);
GetOptions(\%opt,
    'vendor=s', 'config=s', 'session=i', 'dirs=s',
    'receipt=s', 'transcript=s', 'serverlog=s',
    'store=s', 'download=s', 'run-id=s', 'fetch!',
    'probe-order=s',
) or die "bad options\n";

for my $k (qw(vendor config session dirs receipt transcript serverlog store download run-id)) {
    die "missing --$k\n" unless defined $opt{$k};
}

sub make_pair {
    my ($a, $b) = IO::Socket::UNIX->socketpair(AF_UNIX, SOCK_STREAM, PF_UNSPEC)
        or die "socketpair: $!";
    return ($a, $b);
}

# 预建控制连接与充足的数据连接（每次 PASV 消耗一对）。
my ($ctrl_client, $ctrl_server) = make_pair;
my (@client_data, @server_data);
for (1 .. 64) {
    my ($a, $b) = make_pair;
    push @client_data, $a;
    push @server_data, $b;
}

my $pid = fork;
die "fork: $!" unless defined $pid;

if ($pid == 0) {
    close $ctrl_client;
    close $_ for @client_data;
    open my $logfh, '>>:utf8', $opt{serverlog} or die "serverlog: $!";
    $logfh->autoflush(1);
    my $srv = NightShift::FakeFTPServer->new(
        config_path    => $opt{config},
        control_socket => $ctrl_server,
        server_ends    => \@server_data,
        server_log     => $logfh,
    );
    $srv->run;
    exit 0;
}

close $ctrl_server;
close $_ for @server_data;

my $run = NightShift::NightRun->new(
    vendor       => $opt{vendor},
    host         => 'pair://local-double',
    port         => 0,
    account      => 'nightshift',
    password     => 'nightpass',
    download_dir => $opt{download},
    store_path   => $opt{store},
    transcript   => $opt{transcript},
);

my $store = $run->load_store;
my $stderr_saved;
my $error;
eval {
    $stderr_saved = $run->tie_stderr();

    my $ftp = NightShift::FTP::Pair->new(
        control_socket => $ctrl_client,
        data_pool      => \@client_data,
        host           => 'local-double',
        Debug          => 1,
    ) or die "pair connect: $@";
    $run->attach_ftp($ftp, $opt{session});

    my $feat = $run->collect_feat($opt{session});

    my @coverage;
    for my $dir (split /,/, $opt{dirs}) {
        next unless length $dir;
        my $entry = $store->{ $run->store_key($dir) };
        my $hint  = defined $entry ? $entry->{last_success_method} : undef;

        my ($cov, $method) = $run->list_directory(
            session       => $opt{session},
            dir           => $dir,
            hint          => $hint,
            mlsd_declared => $feat->{mlsd_declared},
            (defined $opt{'probe-order'}
                ? (probe_order => [ split /,/, $opt{'probe-order'} ])
                : ()),
        );

        if ($cov->{covered} && $opt{fetch} && @{ $cov->{names} }) {
            for my $name (@{ $cov->{names} }) {
                my $remote = $dir =~ m{/\z} ? "$dir$name" : "$dir/$name";
                $run->fetch_file(session => $opt{session}, remote => $remote);
            }
        }

        if ($cov->{covered}) {
            $store->{ $run->store_key($dir) } = {
                vendor              => $opt{vendor},
                dir                 => $dir,
                last_success_method => $method,
                last_success_code   => 226,
                last_success_at     => NightShift::NightRun->now_stamp,
                receipt             => File::Basename::basename($opt{receipt}),
                empty_listing       => $cov->{empty},
                data_lines          => scalar @{ $cov->{names} },
            };
        }
        push @coverage, $cov;
    }

    $run->quit($opt{session});
    $run->release_stderr($stderr_saved);

    my $all_covered = @coverage && !grep { !$_->{covered} } @coverage;
    $run->write_receipt($opt{receipt}, {
        run_id     => $opt{'run-id'},
        started_at => NightShift::NightRun->now_stamp,
        feat       => {
            code              => 211,
            declared_features => $feat->{declared},
            mlsd_declared     => $feat->{mlsd_declared},
        },
        coverage => \@coverage,
        verdict  => $all_covered ? 'ALL_DIRS_COVERED' : 'COVERAGE_INCOMPLETE',
    });
};
$error = $@;
$run->release_stderr($stderr_saved) if defined $stderr_saved;

$run->save_store($store);
kill 'TERM', $pid;
waitpid $pid, 0;

if ($error) {
    warn "run failed: $error";
    exit 1;
}
print "receipt: $opt{receipt}\n";
exit 0;
